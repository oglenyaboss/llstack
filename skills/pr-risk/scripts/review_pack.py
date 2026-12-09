#!/usr/bin/env python3
"""Build a compact, hard-budgeted review context pack in six fixed sections.

    python3 <skill dir>/scripts/review_pack.py [--base <ref>] [--config <path>]
        [--out <path>] [--spec <path>] [--max-diff-lines <N>] [--worktree] [--help]

The diff is always taken against `git merge-base HEAD <base>`. By default it
is the committed branch snapshot (`<merge_base>...HEAD`); working-tree edits
are ignored. With `--worktree` it also packs staged, unstaged and
non-ignored untracked changes against the merge base, using a temporary
copy of the index so the real index is never mutated. Noisy and generated
files are listed but never lined out in the diff or used for impact searches.
Exit codes: 0 on success, 1 on runtime/git errors, 2 on usage errors.
"""

from __future__ import annotations

import errno
import fnmatch
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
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
    classify,
    load_tiers,
    project_root,
)

RECURRING_FILE = "docs/agents/recurring-findings.md"

USAGE = f"""usage: python3 review_pack.py [--base <ref>] [--config <path>] [--out <path>]
                               [--spec <path>] [--max-diff-lines <N>] [--worktree] [--help]

  --base <ref>          ref to compare HEAD against (default: origin/HEAD)
  --config <path>       tier table; a relative path is read from the project root
                        (default: {TIERS_FILE})
  --out <path>          write the pack to this file instead of stdout
  --spec <path>         spec / plan to include in section 3
  --max-diff-lines <N>  inline diff budget (default: 800)
  --worktree            include staged, unstaged and non-ignored untracked
                        changes against the merge base without mutating the
                        real git index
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
HEADINGS_CAP = 60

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
    worktree: bool = False


@dataclass(frozen=True)
class DiffChunk:
    path: str
    tier: str
    lines: tuple[str, ...]
    added: int
    deleted: int
    old_path: str | None = None
    raw_bytes: bytes | None = None


@dataclass(frozen=True)
class ChangedEntry:
    path: str
    old_path: str | None
    added: int
    deleted: int

    @property
    def label(self) -> str:
        if self.old_path is None:
            return self.path
        return f"{self.old_path} -> {self.path}"

    @property
    def paths(self) -> tuple[str, ...]:
        if self.old_path is None:
            return (self.path,)
        return (self.old_path, self.path)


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
        worktree=False,
    )
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--help", "-h"):
            options.help = True
            index += 1
            continue
        if arg == "--worktree":
            options.worktree = True
            index += 1
            continue
        if arg.startswith("--worktree="):
            raise UsageError(f"--worktree takes no value\n\n{USAGE}")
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


def _git_bytes(
    args: Sequence[str],
    cwd: Path,
    allow_one: bool = False,
    env: Mapping[str, str] | None = None,
    input_data: bytes | None = None,
) -> bytes:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            check=False,
            env=dict(env) if env is not None else None,
            input=input_data,
        )
    except OSError as error:
        raise GitError(str(error)) from error
    stderr = result.stderr.decode("utf-8", "replace")
    if result.returncode != 0 and not (allow_one and result.returncode == 1):
        if stderr:
            sys.stderr.write(stderr)
        message = next((line for line in stderr.splitlines() if line), f"git {args[0]} failed")
        raise GitError(message)
    return result.stdout


def _git(
    args: Sequence[str],
    cwd: Path,
    allow_one: bool = False,
    env: Mapping[str, str] | None = None,
    input_data: bytes | None = None,
) -> str:
    return _git_bytes(args, cwd, allow_one, env=env, input_data=input_data).decode(
        "utf-8", "replace"
    )


@contextmanager
def _worktree_index_env(root: Path) -> Iterator[dict[str, str]]:
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_index = Path(tmp_dir) / "index"
        raw_index = _git(["rev-parse", "--git-path", "index"], root).strip()
        real_index = Path(raw_index)
        if not real_index.is_absolute():
            real_index = root / real_index
        real_stat: os.stat_result | None = None
        if real_index.is_file():
            real_stat = real_index.stat()
            shutil.copy2(real_index, tmp_index)
        env: dict[str, str] = {**os.environ, "GIT_INDEX_FILE": str(tmp_index)}
        untracked = _git_bytes(["ls-files", "--others", "--exclude-standard", "-z"], root, env=env)
        filtered = [path for path in untracked.split(b"\0") if path]
        filtered = [path for path in filtered if _embedded_has_head(root, path)]
        if filtered:
            add_env = {
                key: value
                for key, value in env.items()
                if key
                not in (
                    "GIT_GLOB_PATHSPECS",
                    "GIT_NOGLOB_PATHSPECS",
                    "GIT_ICASE_PATHSPECS",
                    "GIT_LITERAL_PATHSPECS",
                )
            }
            _git_bytes(
                [
                    "--literal-pathspecs",
                    "add",
                    "-N",
                    "--sparse",
                    "--pathspec-from-file=-",
                    "--pathspec-file-nul",
                ],
                root,
                env=add_env,
                input_data=b"\0".join(filtered) + b"\0",
            )
            if real_stat is not None:
                os.utime(tmp_index, ns=(real_stat.st_atime_ns, real_stat.st_mtime_ns))
        yield env


def _embedded_has_head(root: Path, rel_path: bytes) -> bool:
    if not rel_path.endswith(b"/"):
        return True
    nested = root / os.fsdecode(rel_path)
    nested_env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "GIT_DIR",
            "GIT_WORK_TREE",
            "GIT_INDEX_FILE",
            "GIT_OBJECT_DIRECTORY",
            "GIT_ALTERNATE_OBJECT_DIRECTORIES",
            "GIT_COMMON_DIR",
        )
    }
    try:
        output = _git_bytes(
            ["rev-parse", "--verify", "-q", "HEAD"], nested, allow_one=True, env=nested_env
        )
    except GitError:
        return False
    return bool(output.strip())


def _read_worktree_file(root: Path, rel_path: str) -> bytes | None:
    rel = Path(rel_path)
    parts = rel.parts
    if not parts or rel.is_absolute() or any(part == ".." for part in parts):
        return None
    cur = root
    for part in parts[:-1]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            raise RuntimeError(f"cannot read {rel_path}: {error}") from error
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return None
    leaf = cur / parts[-1]
    try:
        file_fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0))
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return None
        raise RuntimeError(f"cannot read {rel_path}: {error}") from error
    try:
        if not stat.S_ISREG(os.fstat(file_fd).st_mode):
            return None
        chunks: list[bytes] = []
        while True:
            chunk = os.read(file_fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as error:
        raise RuntimeError(f"cannot read {rel_path}: {error}") from error
    finally:
        os.close(file_fd)


def _read_head_blob(root: Path, rel_path: str) -> bytes | None:
    listing = _git_bytes(["ls-tree", "-z", "HEAD", "--", rel_path], root)
    if not listing:
        return None
    record = listing.split(b"\0", 1)[0]
    if not record:
        return None
    metadata, separator, path = record.partition(b"\t")
    if not separator or path.decode("utf-8", "replace") != rel_path:
        return None
    parts = metadata.split(b" ")
    if len(parts) != 3:
        return None
    mode, obj_type, oid = parts
    if obj_type != b"blob" or mode not in (b"100644", b"100755"):
        return None
    return _git_bytes(["cat-file", "blob", oid.decode("ascii")], root)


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


def _display_path(path: str) -> str:
    return path.replace("\r", "\\r").replace("\n", "\\n")


def load_tier_table(
    root: Path, options: Options
) -> tuple[Mapping[str, Sequence[re.Pattern[str]]], str | None]:
    if not options.config_explicit:
        if options.worktree:
            blob = _read_worktree_file(root, options.config)
            if blob is None:
                return {}, f"unclassified (no {TIERS_FILE})"
            raw = blob
        else:
            blob = _read_head_blob(root, options.config)
            if blob is None:
                return {}, f"unclassified (no {TIERS_FILE})"
            raw = blob
        return load_tiers(raw.decode("utf-8", "replace"), options.config), None
    path = Path(options.config)
    if not path.is_absolute():
        path = root / path
    if not path.is_file():
        raise RuntimeError(f"{options.config} not found in {root}")
    text = path.read_bytes().decode("utf-8", "replace")
    return load_tiers(text, options.config), None


def changed_entries(
    root: Path,
    merge_base: str,
    worktree: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[ChangedEntry]:
    if worktree:
        output = _git(
            ["diff", "--numstat", "-z", "-M", merge_base, "--"],
            root,
            env=env,
        )
    else:
        output = _git(
            ["--attr-source=HEAD", "diff", "--numstat", "-z", "-M", merge_base, "HEAD", "--"],
            root,
        )
    fields = output.split("\0")
    entries: list[ChangedEntry] = []
    index = 0
    while index < len(fields):
        field = fields[index]
        index += 1
        if not field:
            continue
        parts = field.split("\t", 2)
        if len(parts) != 3:
            raise RuntimeError(f"unexpected numstat record: {field!r}")
        added_text, deleted_text, path = parts
        added = 0 if added_text == "-" else int(added_text)
        deleted = 0 if deleted_text == "-" else int(deleted_text)
        if path:
            entries.append(ChangedEntry(path=path, old_path=None, added=added, deleted=deleted))
            continue
        if index + 1 >= len(fields):
            raise RuntimeError(f"incomplete rename record: {field!r}")
        old_path, new_path = fields[index], fields[index + 1]
        index += 2
        if not old_path or not new_path:
            raise RuntimeError(f"incomplete rename record: {field!r}")
        entries.append(ChangedEntry(path=new_path, old_path=old_path, added=added, deleted=deleted))
    return entries


def entry_tier(entry: ChangedEntry, tiers: Mapping[str, Sequence[re.Pattern[str]]]) -> str:
    if not tiers:
        return "medium"
    return classify(list(entry.paths), tiers).tier


def entry_is_noisy(entry: ChangedEntry) -> bool:
    return is_noisy(entry.path) and (entry.old_path is None or is_noisy(entry.old_path))


def _partition_full_diff(raw_diff: bytes) -> list[bytes]:
    lines = raw_diff.split(b"\n")
    trailing_newline = False
    if lines and lines[-1] == b"":
        lines.pop()
        trailing_newline = True
    blocks: list[list[bytes]] = []
    headers: list[bytes] = []
    for line in lines:
        if line.startswith(b"diff --git "):
            if blocks and line == headers[-1]:
                blocks[-1].append(line)
                continue
            blocks.append([line])
            headers.append(line)
        elif blocks:
            blocks[-1].append(line)
    suffix = b"\n" if trailing_newline else b""
    return [b"\n".join(block) + suffix for block in blocks]


def collect_diff_chunks(
    cwd: Path,
    merge_base: str,
    entries: Sequence[tuple[ChangedEntry, str]],
    worktree: bool = False,
    env: Mapping[str, str] | None = None,
) -> list[DiffChunk]:
    if worktree:
        diff_args = [
            "diff",
            "-U3",
            "-M",
            "--no-ext-diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            merge_base,
            "--",
        ]
    else:
        diff_args = [
            "--attr-source=HEAD",
            "diff",
            "-U3",
            "-M",
            "--no-ext-diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            merge_base,
            "HEAD",
            "--",
        ]
    raw_diff = _git_bytes(diff_args, cwd, env=env)
    blocks = _partition_full_diff(raw_diff)
    if len(blocks) != len(entries):
        raise RuntimeError(
            f"diff/entry mismatch: {len(blocks)} diff blocks for {len(entries)} entries"
        )
    chunks: list[DiffChunk] = []
    for (entry, tier), raw_bytes in zip(entries, blocks):
        if entry_is_noisy(entry):
            continue
        if not raw_bytes:
            raise RuntimeError(f"empty diff block for {entry.label}")
        decoded = (
            raw_bytes[:-1].decode("utf-8", "replace")
            if raw_bytes.endswith(b"\n")
            else raw_bytes.decode("utf-8", "replace")
        )
        lines = tuple(line[:-1] if line.endswith("\r") else line for line in decoded.split("\n"))
        chunks.append(
            DiffChunk(
                path=entry.label,
                tier=tier,
                lines=lines,
                added=entry.added,
                deleted=entry.deleted,
                old_path=entry.old_path,
                raw_bytes=raw_bytes,
            )
        )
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


def _grep_matches(
    cwd: Path,
    args: Sequence[str],
    excluded: set[str],
    env: Mapping[str, str] | None = None,
    strip_head_prefix: bool = True,
) -> list[GrepMatch]:
    output = _git(args, cwd, allow_one=True, env=env)
    matches: list[GrepMatch] = []
    pos = 0
    while pos < len(output):
        path_end = output.find("\0", pos)
        if path_end < 0:
            break
        number_end = output.find("\0", path_end + 1)
        if number_end < 0:
            break
        text_start = number_end + 1
        text_end = output.find("\n", text_start)
        if text_end < 0:
            text_end = len(output)
        path = output[pos:path_end]
        number = output[path_end + 1 : number_end]
        text = output[text_start:text_end]
        pos = text_end + 1 if text_end < len(output) else len(output)
        if strip_head_prefix and path.startswith("HEAD:"):
            path = path[5:]
        if path in excluded or is_noisy(path):
            continue
        try:
            line_no = int(number)
        except ValueError:
            continue
        if text.endswith("\r"):
            text = text[:-1]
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
        lines.extend(f"- `{_display_path(path)}`" for path in files) if files else lines.append(
            "- none"
        )
        lines.append("")
    lines.append("git diff --stat:")
    stat_lines = stat.strip().splitlines()
    if stat_lines:
        lines.extend(["```text", *stat_lines, "```"])
    else:
        lines.append("none")
    lines.extend(["", "Excluded noisy/generated files:"])
    lines.extend(f"- `{_display_path(path)}`" for path in excluded) if excluded else lines.append(
        "- none"
    )
    return "\n".join(lines)


def build_commits_section(log: str, worktree: bool = False, worktree_dirty: bool = False) -> str:
    lines = ["## 2. Commits", ""]
    commits = log.strip().splitlines()
    if commits:
        lines.extend(["```text", *commits, "```"])
        if worktree and worktree_dirty:
            lines.extend(["", "(includes working tree changes)"])
    elif worktree:
        lines.append("none (working tree changes only)")
    else:
        lines.append("none")
    return "\n".join(lines)


def _text_block(label: str, raw_bytes: bytes, inline_limit: int) -> list[str]:
    lines = raw_bytes.decode("utf-8", "replace").splitlines()
    if len(lines) <= inline_limit:
        result = [f"{label} ({len(lines)} lines):"]
        result.extend(lines) if lines else result.append("(empty)")
        return result
    result = [f"{label} ({len(lines)} lines, headings only):"]
    headings = [
        f"{label}:{number}: {line}"
        for number, line in enumerate(lines, 1)
        if re.match(r"^#+ ", line)
    ]
    if len(headings) > HEADINGS_CAP:
        headings = [
            *headings[: HEADINGS_CAP - 1],
            f"... +{len(headings) - (HEADINGS_CAP - 1)} more headings omitted",
        ]
    result.extend(headings) if headings else result.append("- none")
    return result


def _file_block(path: Path, inline_limit: int) -> list[str]:
    return _text_block(str(path), path.read_bytes(), inline_limit)


def build_context_section(root: Path, spec_path: Path | None, worktree: bool = False) -> str:
    lines = ["## 3. Recurring Findings & Spec", "", "Recurring findings:"]
    if worktree:
        recurring = _read_worktree_file(root, RECURRING_FILE)
    else:
        recurring = _read_head_blob(root, RECURRING_FILE)
    if recurring is not None:
        lines.extend(_text_block(RECURRING_FILE, recurring, RECURRING_INLINE_LIMIT))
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
        full: list[bytes] = []
        start = 1
        for chunk in chunks:
            raw_bytes = chunk.raw_bytes
            if raw_bytes is None:
                raw_bytes = ("\n".join(chunk.lines) + "\n").encode("utf-8")
            if raw_bytes and not raw_bytes.endswith(b"\n"):
                raw_bytes += b"\n"
            end = start + raw_bytes.count(b"\n") - 1
            lines.append(
                f"- `{_display_path(chunk.path)}` ({chunk.tier}, +{chunk.added}/-{chunk.deleted}) "
                f"→ `{patch_path}:{start}-{end}`"
            )
            full.append(raw_bytes)
            start = end + 1
        patch_path.write_bytes(b"".join(full))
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
    cwd: Path,
    chunks: Sequence[DiffChunk],
    changed: set[str],
    worktree: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[str, list[str]]:
    symbols = ranked_symbols(chunks)
    lines = ["## 5. External Impact Map", ""]
    if not symbols:
        lines.append("none")
        return "\n".join(lines), symbols
    for symbol in symbols:
        if worktree:
            matches = _grep_matches(
                cwd,
                [
                    "-c",
                    "core.quotePath=false",
                    "grep",
                    "-z",
                    "-n",
                    "-I",
                    "-F",
                    "-w",
                    "-e",
                    symbol,
                    "--",
                ],
                changed,
                env=env,
                strip_head_prefix=False,
            )
        else:
            matches = _grep_matches(
                cwd,
                [
                    "--attr-source=HEAD",
                    "-c",
                    "core.quotePath=false",
                    "grep",
                    "-z",
                    "-n",
                    "-I",
                    "-F",
                    "-w",
                    "-e",
                    symbol,
                    "HEAD",
                    "--",
                ],
                changed,
            )
        matches.sort(key=lambda match: (match.path, match.line_no))
        lines.append(f"`{symbol}` — {len(matches)} external usages")
        for match in matches[:MATCHES_PER_SYMBOL]:
            lines.append(f"{_display_path(match.path)}:{match.line_no}: {_trim(match.text)}")
        if len(matches) > MATCHES_PER_SYMBOL:
            lines.append(f"... +{len(matches) - MATCHES_PER_SYMBOL} more")
    if len(lines) > IMPACT_LINE_CAP:
        lines = lines[: IMPACT_LINE_CAP - 1]
        lines.append(f"... section truncated at {IMPACT_LINE_CAP} lines")
    return "\n".join(lines), symbols


def _doc_needles(entries: Sequence[ChangedEntry], symbols: Sequence[str]) -> list[str]:
    needles: list[str] = []
    for entry in entries:
        for path in entry.paths:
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
    cwd: Path,
    entries: Sequence[ChangedEntry],
    symbols: Sequence[str],
    changed: set[str],
    worktree: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    lines = ["## 6. Doc Drift Candidates", ""]
    seen: set[tuple[str, int]] = set()
    matches: list[GrepMatch] = []
    for needle in _doc_needles(entries, symbols):
        if worktree:
            grep_args = [
                "-c",
                "core.quotePath=false",
                "grep",
                "-z",
                "-n",
                "-I",
                "-F",
                "-e",
                needle,
                "--",
                "*.md",
            ]
            found = _grep_matches(cwd, grep_args, changed, env=env, strip_head_prefix=False)
        else:
            grep_args = [
                "--attr-source=HEAD",
                "-c",
                "core.quotePath=false",
                "grep",
                "-z",
                "-n",
                "-I",
                "-F",
                "-e",
                needle,
                "HEAD",
                "--",
                "*.md",
            ]
            found = _grep_matches(cwd, grep_args, changed)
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
        lines.append(f"{_display_path(match.path)}:{match.line_no}: {_trim(match.text)}")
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
    with ExitStack() as stack:
        git_env: Mapping[str, str] | None = (
            stack.enter_context(_worktree_index_env(root)) if options.worktree else None
        )
        try:
            entries = changed_entries(root, merge_base, worktree=options.worktree, env=git_env)
        except GitError as error:
            raise RuntimeError(f"cannot compare against base {options.base}: {error}") from error
        if not entries:
            raise RuntimeError("empty diff: nothing to pack")
        tiered = [(entry, entry_tier(entry, tiers)) for entry in entries]
        chunks = collect_diff_chunks(
            root, merge_base, tiered, worktree=options.worktree, env=git_env
        )
        chunks.sort(key=lambda chunk: (ORDER.index(chunk.tier), chunk.path))
        ranked = sorted(tiered, key=lambda item: (ORDER.index(item[1]), item[0].label))
        tier_label = next(tier for tier in ORDER if any(item[1] == tier for item in tiered))
        label = tier_label if unclassified_label is None else unclassified_label
        classification = Classification(
            tier=label,
            files={
                tier: [entry.label for entry, entry_tier in ranked if entry_tier == tier]
                for tier in ORDER
            },
        )
        excluded = [entry.label for entry, _tier in ranked if entry_is_noisy(entry)]
        code_entries = [(entry, tier) for entry, tier in ranked if not entry_is_noisy(entry)]
        if options.worktree:
            stat = _git(["diff", "--stat", "-M", merge_base, "--"], root, env=git_env)
        else:
            stat = _git(
                ["--attr-source=HEAD", "diff", "--stat", "-M", merge_base, "HEAD", "--"], root
            )
        log = _git(["log", "--oneline", f"{merge_base}..HEAD", "--"], root)
        worktree_dirty = False
        if options.worktree:
            worktree_dirty = bool(
                _git_bytes(["diff", "--name-only", "-z", "HEAD", "--"], root, env=git_env)
            )
        out_path = _resolve_output(cwd, options.out) if options.out is not None else None
        changed: set[str] = set()
        for entry in entries:
            changed.update(entry.paths)
        sections = [
            build_risk_section(label, classification, stat, excluded),
            build_commits_section(log, worktree=options.worktree, worktree_dirty=worktree_dirty),
            build_context_section(root, spec_path, worktree=options.worktree),
            build_diff_section(chunks, options.max_diff_lines, out_path),
        ]
        impact, symbols = build_impact_section(
            root, chunks, changed, worktree=options.worktree, env=git_env
        )
        sections.append(impact)
        sections.append(
            build_doc_drift_section(
                root,
                [entry for entry, _ in code_entries],
                symbols,
                changed,
                worktree=options.worktree,
                env=git_env,
            )
        )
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
