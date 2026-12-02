#!/usr/bin/env python3
"""Build a compact, hard-budgeted review context pack in six fixed sections.

    python3 <skill dir>/scripts/review_pack.py [--base <ref>] [--config <path>]
        [--out <path>] [--spec <path>] [--max-diff-lines <N>] [--help]

The diff is always taken against `git merge-base HEAD <base>` so that staged and
working-tree edits are included. Noisy and generated files are listed but never
lined out in the diff or used for impact searches. Exit codes: 0 on success,
1 on runtime/git errors, 2 on usage errors.
"""

from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from risk import (  # noqa: E402
    ORDER,
    TIERS_FILE,
    Classification,
    GitError,
    changed_files,
    classify,
    load_tiers,
    project_root,
)

USAGE = f"""usage: python3 review_pack.py [--base <ref>] [--config <path>] [--out <path>]
                               [--spec <path>] [--max-diff-lines <N>] [--help]

  --base <ref>          ref to compare the working tree against (default: origin/HEAD)
  --config <path>       tier table; a relative path is read from the project root
                        (default: {TIERS_FILE})
  --out <path>          write the pack to this file instead of stdout
  --spec <path>         spec / plan to include in section 3
  --max-diff-lines <N>  inline diff budget (default: 800)
  --help                print this and exit

Prints six fixed sections. Exit 0 on success, 1 on runtime/git errors, 2 on
usage errors."""

OPTION = re.compile(r"--(base|config|out|spec|max-diff-lines)(?:=(.*))?")

NOISY_PATTERNS = (
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "Cargo.lock",
    "go.sum",
    "*.min.js",
    "*.min.css",
    "*.snap",
    "*.generated.*",
    "*.pb.go",
)

GENERIC_DOC_NAMES = frozenset(
    {"index.ts", "index.js", "__init__.py", "main.py", "main.go", "mod.rs", "lib.rs", "README.md"}
)

STOPWORDS = frozenset(
    {
        "main",
        "init",
        "setup",
        "teardown",
        "close",
        "open",
        "read",
        "write",
        "load",
        "save",
        "parse",
        "format",
        "render",
        "update",
        "create",
        "delete",
        "check",
        "value",
        "error",
        "index",
        "config",
        "options",
        "result",
        "status",
        "state",
        "client",
        "server",
        "handler",
        "default",
    }
)

MAX_SYMBOLS = 15
MATCHES_PER_SYMBOL = 8
IMPACT_LINE_CAP = 120
DOC_LINE_CAP = 40
RECURRING_INLINE_LIMIT = 120
SPEC_INLINE_LIMIT = 150

PY_SYMBOL = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")
TS_SYMBOL = re.compile(
    r"^\s*export\s+(?:default\s+)?(?:async\s+)?"
    r"(?:function|const|let|class|type|interface|enum)\s+([A-Za-z_$][A-Za-z0-9_$]*)"
)
GO_SYMBOL = re.compile(
    r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Z][A-Za-z0-9_]*)|"
    r"^\s*type\s+([A-Z][A-Za-z0-9_]*)"
)
RUST_SYMBOL = re.compile(
    r"^\s*pub(?:\([^)]*\))?\s+(?:async\s+)?"
    r"(?:fn|struct|enum|trait|type|const)\s+([A-Za-z_][A-Za-z0-9_]*)"
)


class UsageError(Exception):
    pass


@dataclass
class Options:
    base: str
    config: str
    config_explicit: bool
    out: str | None
    spec: str | None
    max_diff_lines: int
    help: bool


@dataclass(frozen=True)
class DiffChunk:
    path: str
    tier: str
    lines: tuple[str, ...]
    added: int
    deleted: int


@dataclass(frozen=True)
class GrepMatch:
    path: str
    line_no: int
    text: str


def parse_args(argv: Sequence[str]) -> Options:
    options = Options(
        base="origin/HEAD",
        config=TIERS_FILE,
        config_explicit=False,
        out=None,
        spec=None,
        max_diff_lines=800,
        help=False,
    )
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--help", "-h"):
            options.help = True
            index += 1
            continue
        match = OPTION.fullmatch(arg)
        if match is None:
            raise UsageError(f'unknown argument "{arg}"\n\n{USAGE}')
        name = match.group(1)
        inline = match.group(2)
        if inline is None:
            index += 1
            if index >= len(argv):
                raise UsageError(f"--{name} needs a value\n\n{USAGE}")
            value = argv[index]
        else:
            value = inline
        if not value or value.startswith("--"):
            raise UsageError(f"--{name} needs a value\n\n{USAGE}")
        if name == "max-diff-lines":
            try:
                budget = int(value)
            except ValueError as error:
                raise UsageError(
                    f"--max-diff-lines must be a positive integer\n\n{USAGE}"
                ) from error
            if budget <= 0:
                raise UsageError(f"--max-diff-lines must be a positive integer\n\n{USAGE}")
            options.max_diff_lines = budget
        elif name == "base":
            options.base = value
        elif name == "config":
            options.config = value
            options.config_explicit = True
        elif name == "out":
            options.out = value
        else:
            options.spec = value
        index += 1
    return options


def _git(args: Sequence[str], cwd: Path, allow_one: bool = False) -> str:
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)
    except OSError as error:
        raise GitError(str(error)) from error
    stdout = result.stdout.decode("utf-8", "replace")
    stderr = result.stderr.decode("utf-8", "replace")
    if result.returncode != 0 and not (allow_one and result.returncode == 1):
        if stderr:
            sys.stderr.write(stderr)
        message = next((line for line in stderr.splitlines() if line), f"git {args[0]} failed")
        raise GitError(message)
    return stdout


def _resolve_input(root: Path, cwd: Path, value: str) -> Path:
    path = Path(value)
    if path.is_absolute():
        return path
    rooted = root / path
    if rooted.exists():
        return rooted
    local = cwd / path
    return local if local.exists() else rooted


def _resolve_output(cwd: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else cwd / path


def _patch_path(out_path: Path) -> Path:
    if out_path.suffix:
        return out_path.with_suffix(".diff.patch")
    return Path(f"{out_path}.diff.patch")


def is_noisy(path: str) -> bool:
    name = Path(path).name
    return any(
        fnmatch.fnmatch(path, pattern) or fnmatch.fnmatch(name, pattern)
        for pattern in NOISY_PATTERNS
    )


def _trim(text: str, limit: int = 140) -> str:
    stripped = text.strip()
    if len(stripped) <= limit:
        return stripped
    return stripped[: limit - 3] + "..."


def load_tier_table(
    root: Path, options: Options
) -> tuple[Mapping[str, Sequence[re.Pattern[str]]], str | None]:
    path = Path(options.config)
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        if options.config_explicit:
            raise RuntimeError(f"{options.config} not found in {root}")
        return {}, f"unclassified (no {TIERS_FILE})"
    text = path.read_bytes().decode("utf-8", "replace")
    return load_tiers(text, options.config), None


def ranked_paths(classification: Classification) -> list[tuple[str, str]]:
    return [(path, tier) for tier in ORDER for path in sorted(classification.files[tier])]


def collect_diff_chunks(
    cwd: Path, merge_base: str, paths: Sequence[tuple[str, str]]
) -> list[DiffChunk]:
    chunks: list[DiffChunk] = []
    for path, tier in paths:
        if is_noisy(path):
            continue
        text = _git(["diff", "-U3", "--no-ext-diff", merge_base, "--", path], cwd)
        lines = tuple(text.splitlines())
        if not lines:
            continue
        added = sum(1 for line in lines if line.startswith("+") and not line.startswith("+++"))
        deleted = sum(1 for line in lines if line.startswith("-") and not line.startswith("---"))
        chunks.append(DiffChunk(path=path, tier=tier, lines=lines, added=added, deleted=deleted))
    return chunks


def inline_within_budget(
    chunks: Sequence[Sequence[str]], budget: int
) -> tuple[list[str], bool, int]:
    selected: list[str] = []
    used = 0
    inlined = 0
    for chunk in chunks:
        lines = list(chunk)
        if used + len(lines) <= budget:
            selected.extend(lines)
            used += len(lines)
            inlined += 1
        elif used == 0:
            selected.extend(lines[:budget])
            return selected, True, 1
        else:
            break
    return selected, False, inlined


def is_public_symbol(name: str) -> bool:
    return (
        len(name) >= 4
        and not name.startswith("_")
        and not name.startswith("test_")
        and not name.startswith("Test")
        and name not in STOPWORDS
    )


def extract_symbols(path: str, lines: Iterable[str]) -> list[str]:
    if path.endswith(".py"):
        patterns = (PY_SYMBOL,)
    elif path.endswith((".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")):
        patterns = (TS_SYMBOL,)
    elif path.endswith(".go"):
        patterns = (GO_SYMBOL,)
    elif path.endswith(".rs"):
        patterns = (RUST_SYMBOL,)
    else:
        return []
    found: list[str] = []
    for raw in lines:
        if not raw.startswith(("+", "-")) or raw.startswith(("+++", "---")):
            continue
        code = raw[1:]
        for pattern in patterns:
            for match in pattern.finditer(code):
                name = next((group for group in match.groups() if group), None)
                if name is not None and is_public_symbol(name) and name not in found:
                    found.append(name)
    return found


def ranked_symbols(chunks: Sequence[DiffChunk]) -> list[str]:
    symbols: list[str] = []
    for chunk in chunks:
        for name in extract_symbols(chunk.path, chunk.lines):
            if name not in symbols:
                symbols.append(name)
                if len(symbols) == MAX_SYMBOLS:
                    return symbols
    return symbols


def _grep_matches(cwd: Path, args: Sequence[str], excluded: set[str]) -> list[GrepMatch]:
    output = _git(args, cwd, allow_one=True)
    matches: list[GrepMatch] = []
    for raw in output.splitlines():
        parts = raw.split(":", 2)
        if len(parts) != 3:
            continue
        path, number, text = parts
        if path in excluded or is_noisy(path):
            continue
        try:
            line_no = int(number)
        except ValueError:
            continue
        matches.append(GrepMatch(path=path, line_no=line_no, text=text))
    return matches


def build_risk_section(
    label: str,
    classification: Classification,
    stat: str,
    excluded: Sequence[str],
) -> str:
    lines = ["## 1. Risk & Changed Files", "", f"Tier: {label}", ""]
    for tier in ORDER:
        lines.append(f"{tier}:")
        files = sorted(classification.files[tier])
        lines.extend(f"- `{path}`" for path in files) if files else lines.append("- none")
        lines.append("")
    lines.append("git diff --stat:")
    stat_lines = stat.strip().splitlines()
    if stat_lines:
        lines.extend(["```text", *stat_lines, "```"])
    else:
        lines.append("none")
    lines.extend(["", "Excluded noisy/generated files:"])
    lines.extend(f"- `{path}`" for path in excluded) if excluded else lines.append("- none")
    return "\n".join(lines)


def build_commits_section(log: str) -> str:
    lines = ["## 2. Commits", ""]
    commits = log.strip().splitlines()
    if commits:
        lines.extend(["```text", *commits, "```"])
    else:
        lines.append("(uncommitted changes only)")
    return "\n".join(lines)


def _file_block(path: Path, inline_limit: int) -> list[str]:
    lines = path.read_bytes().decode("utf-8", "replace").splitlines()
    if len(lines) <= inline_limit:
        result = [f"{path} ({len(lines)} lines):"]
        result.extend(lines) if lines else result.append("(empty)")
        return result
    result = [f"{path} ({len(lines)} lines, headings only):"]
    headings = [
        f"{path}:{number}: {line}"
        for number, line in enumerate(lines, 1)
        if re.match(r"^#+ ", line)
    ]
    result.extend(headings) if headings else result.append("- none")
    return result


def build_context_section(root: Path, spec_path: Path | None) -> str:
    lines = ["## 3. Recurring Findings & Spec", "", "Recurring findings:"]
    recurring = root / "docs" / "agents" / "recurring-findings.md"
    if recurring.is_file():
        lines.extend(_file_block(recurring, RECURRING_INLINE_LIMIT))
    else:
        lines.append("none")
    lines.extend(["", "Spec:"])
    if spec_path is None:
        lines.append("none")
    elif spec_path.name in ("README.md", "AGENTS.md", "CLAUDE.md"):
        lines.append("none (generic repository docs are not included)")
    else:
        lines.extend(_file_block(spec_path, SPEC_INLINE_LIMIT))
    return "\n".join(lines)


def build_diff_section(chunks: Sequence[DiffChunk], budget: int, out_path: Path | None) -> str:
    total = sum(len(chunk.lines) for chunk in chunks)
    lines = ["## 4. Diff", ""]
    if total == 0:
        lines.append("none")
        return "\n".join(lines)
    if total > budget and out_path is not None:
        patch_path = _patch_path(out_path)
        patch_path.parent.mkdir(parents=True, exist_ok=True)
        full: list[str] = []
        for chunk in chunks:
            start = len(full) + 1
            full.extend(chunk.lines)
            end = len(full)
            lines.append(
                f"- `{chunk.path}` ({chunk.tier}, +{chunk.added}/-{chunk.deleted}) "
                f"→ `{patch_path}:{start}-{end}`"
            )
        patch_path.write_text("\n".join(full) + "\n", encoding="utf-8")
        lines.append("")
        lines.append(f"Full ordered diff ({total} lines) written to `{patch_path}`.")
    elif total > budget:
        lines.append(f"Full diff is {total} lines over budget {budget}; pass --out to spill it.")
    inline, truncated, inlined = inline_within_budget([chunk.lines for chunk in chunks], budget)
    lines.extend(["", "```diff", *inline, "```"])
    if total <= budget:
        return "\n".join(lines)
    if truncated:
        lines.append(f"(truncated to the first chunk at {budget} lines)")
    if out_path is None:
        lines.append(f"(inlined {inlined} of {len(chunks)} files; pass --out)")
    else:
        lines.append(f"(inlined {inlined} of {len(chunks)} files; see {patch_path})")
    return "\n".join(lines)


def build_impact_section(
    cwd: Path, chunks: Sequence[DiffChunk], changed: set[str]
) -> tuple[str, list[str]]:
    symbols = ranked_symbols(chunks)
    lines = ["## 5. External Impact Map", ""]
    if not symbols:
        lines.append("none")
        return "\n".join(lines), symbols
    for symbol in symbols:
        matches = _grep_matches(cwd, ["grep", "-n", "-I", "-F", "-w", "-e", symbol, "--"], changed)
        matches.sort(key=lambda match: (match.path, match.line_no))
        lines.append(f"`{symbol}` — {len(matches)} external usages")
        for match in matches[:MATCHES_PER_SYMBOL]:
            lines.append(f"{match.path}:{match.line_no}: {_trim(match.text)}")
        if len(matches) > MATCHES_PER_SYMBOL:
            lines.append(f"... +{len(matches) - MATCHES_PER_SYMBOL} more")
    if len(lines) > IMPACT_LINE_CAP:
        lines = lines[: IMPACT_LINE_CAP - 1]
        lines.append(f"... section truncated at {IMPACT_LINE_CAP} lines")
    return "\n".join(lines), symbols


def _doc_needles(paths: Sequence[tuple[str, str]], symbols: Sequence[str]) -> list[str]:
    needles: list[str] = []
    for path, _tier in paths:
        if path.lower().endswith((".md", ".rst", ".adoc")):
            continue
        name = Path(path).name
        if name in GENERIC_DOC_NAMES:
            continue
        stem = Path(path).stem
        if len(stem) >= 4 and not stem.startswith("_") and stem not in needles:
            needles.append(stem)
    for symbol in symbols:
        if symbol not in needles:
            needles.append(symbol)
    return needles


def build_doc_drift_section(
    cwd: Path, paths: Sequence[tuple[str, str]], symbols: Sequence[str], changed: set[str]
) -> str:
    lines = ["## 6. Doc Drift Candidates", ""]
    seen: set[tuple[str, int]] = set()
    matches: list[GrepMatch] = []
    for needle in _doc_needles(paths, symbols):
        found = _grep_matches(cwd, ["grep", "-n", "-I", "-F", "-e", needle, "--", "*.md"], changed)
        for match in found:
            if match.path.startswith("docs/research/"):
                continue
            key = (match.path, match.line_no)
            if key in seen:
                continue
            seen.add(key)
            matches.append(match)
    matches.sort(key=lambda match: (match.path, match.line_no, match.text))
    if not matches:
        lines.append("none")
    for match in matches[:DOC_LINE_CAP]:
        lines.append(f"{match.path}:{match.line_no}: {_trim(match.text)}")
    if len(lines) > DOC_LINE_CAP:
        lines = lines[: DOC_LINE_CAP - 1]
        lines.append(f"... section truncated at {DOC_LINE_CAP} lines")
    return "\n".join(lines)


def main() -> None:
    options = parse_args(sys.argv[1:])
    if options.help:
        print(USAGE)
        return
    cwd = Path.cwd()
    root = Path(project_root(cwd))
    tiers, unclassified_label = load_tier_table(root, options)
    spec_path: Path | None = None
    if options.spec is not None:
        spec_path = _resolve_input(root, cwd, options.spec)
        if not spec_path.is_file():
            raise RuntimeError(f"{options.spec} not found in {root}")
    try:
        merge_base = _git(["merge-base", "HEAD", options.base], root).strip()
    except GitError as error:
        raise RuntimeError(f"cannot compare against base {options.base}: {error}") from error
    if not merge_base:
        raise RuntimeError(f"cannot compare against base {options.base}: no merge base")
    try:
        files = changed_files(options.base, root)
    except GitError as error:
        raise RuntimeError(f"cannot compare against base {options.base}: {error}") from error
    if not files:
        raise RuntimeError("empty diff: nothing to pack")
    if unclassified_label is None:
        classification = classify(files, tiers)
        label = classification.tier
    else:
        classification = Classification(
            tier=unclassified_label,
            files={"high": [], "medium": list(files), "low": []},
        )
        label = unclassified_label
    ranked = ranked_paths(classification)
    excluded = [path for path, _tier in ranked if is_noisy(path)]
    code_paths = [(path, tier) for path, tier in ranked if not is_noisy(path)]
    chunks = collect_diff_chunks(root, merge_base, code_paths)
    stat = _git(["diff", "--stat", merge_base], root)
    log = _git(["log", "--oneline", f"{merge_base}..HEAD"], root)
    out_path = _resolve_output(cwd, options.out) if options.out is not None else None
    changed = set(files)
    sections = [
        build_risk_section(label, classification, stat, excluded),
        build_commits_section(log),
        build_context_section(root, spec_path),
        build_diff_section(chunks, options.max_diff_lines, out_path),
    ]
    impact, symbols = build_impact_section(root, chunks, changed)
    sections.append(impact)
    sections.append(build_doc_drift_section(root, code_paths, symbols, changed))
    pack = "\n\n".join(sections) + "\n"
    if out_path is None:
        sys.stdout.write(pack)
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(pack, encoding="utf-8")


def _run() -> None:
    try:
        main()
    except UsageError as error:
        print(f"review_pack.py: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    except Exception as error:
        print(f"review_pack.py: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__" and Path(sys.argv[0]).resolve() == Path(__file__).resolve():
    _run()
