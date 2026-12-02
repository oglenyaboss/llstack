#!/usr/bin/env python3
"""PR risk tier from the branch diff (see references/review-policy.md).

    python3 <skill dir>/scripts/risk.py [--base <ref>] [--config <path>]

The "path -> tier" table is .github/risk-tiers.yml in the project root;
--config names another table, resolved against the project root.
A file matching both high and low (e.g. a test or doc inside a high path)
is medium; else high if it matches high; else low if it matches low; else medium.
The PR tier is the maximum over files. The first output line is the tier;
then the files that determined it. An empty diff exits 1: "nothing to
classify" is not "low risk".
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

TIERS_FILE = ".github/risk-tiers.yml"

ORDER = ("high", "medium", "low")

USAGE = f"""usage: python3 risk.py [--base <ref>] [--config <path>]

  --base <ref>     ref to compare the working tree against (default: origin/HEAD)
  --config <path>  tier table; a relative path is read from the project root
                   (default: {TIERS_FILE})
  --help           print this and exit

Prints the tier (low | medium | high), then the files that set it.
Exit 0 classified, 1 could not classify, 2 usage error."""

OPTION = re.compile(r"--(base|config)(?:=(.*))?")


class UsageError(Exception):
    pass


class GitError(Exception):
    pass


@dataclass
class Options:
    base: str
    config: str
    help: bool


@dataclass(frozen=True)
class Classification:
    tier: str
    files: dict[str, list[str]]


def load_tiers(text: str, source: str = TIERS_FILE) -> dict[str, list[re.Pattern[str]]]:
    parsed = parse_filters_yaml(text, source)
    for key in parsed:
        if key not in ("high", "low"):
            raise ValueError(
                f'{source}: tier "{key}" is not supported '
                "(only high and low; medium is the default)"
            )
    return {
        "high": [glob_to_regex(pattern) for pattern in parsed.get("high", [])],
        "low": [glob_to_regex(pattern) for pattern in parsed.get("low", [])],
    }


def classify(
    files: Sequence[str], tiers: Mapping[str, Sequence[re.Pattern[str]]]
) -> Classification:
    if not files:
        raise ValueError("empty diff: nothing to classify")
    grouped: dict[str, list[str]] = {"high": [], "medium": [], "low": []}
    for path in files:
        high = any(pattern.fullmatch(path) for pattern in tiers["high"])
        low = any(pattern.fullmatch(path) for pattern in tiers["low"])
        if high and low:
            tier = "medium"
        elif high:
            tier = "high"
        elif low:
            tier = "low"
        else:
            tier = "medium"
        grouped[tier].append(path)
    return Classification(tier=next(tier for tier in ORDER if grouped[tier]), files=grouped)


def parse_filters_yaml(text: str, source: str = TIERS_FILE) -> dict[str, list[str]]:
    filters: dict[str, list[str]] = {}
    current: str | None = None
    for raw_line in text.split("\n"):
        line = raw_line.replace("\t", "  ")
        trimmed = line.strip()
        if not trimmed or trimmed.startswith("#"):
            continue

        item = re.fullmatch(r"-\s+(.+)", trimmed)
        if item is not None:
            if current is None:
                raise ValueError(f"{source}: list item outside a tier: {trimmed}")
            value = _item_value(item.group(1), source)
            if not value:
                raise ValueError(f"{source}: empty pattern in tier {current}")
            filters[current].append(value)
            continue

        key = re.fullmatch(r"([^\s\ufeff]+):([^\r\n\u2028\u2029]*)", line)
        if key is not None:
            rest = key.group(2)
            empty_flow_list = re.fullmatch(r"\s*\[\s*\]\s*(?:#.*)?", rest)
            list_intro = re.fullmatch(r"\s*(?:#.*)?", rest)
            if empty_flow_list is None and list_intro is None:
                raise ValueError(f"{source}: unsupported line (fail-closed): {raw_line}")
            current = key.group(1)
            if current in filters:
                raise ValueError(f"{source}: duplicate tier {current}")
            filters[current] = []
            continue

        raise ValueError(f"{source}: unsupported line (fail-closed): {raw_line}")
    if not filters:
        raise ValueError(f"{source}: no tiers found")
    return filters


def _item_value(raw: str, source: str) -> str:
    def fail(message: str) -> ValueError:
        return ValueError(f"{source}: {message}: {raw}")

    if raw.startswith('"'):
        end = -1
        index = 1
        while index < len(raw):
            if raw[index] == "\\":
                index += 2
                continue
            if raw[index] == '"':
                end = index
                break
            index += 1
        if end == -1:
            raise fail("unterminated double-quoted pattern")
        if re.fullmatch(r"\s*(?:#.*)?", raw[end + 1 :]) is None:
            raise fail("trailing content after a quoted pattern (fail-closed)")
        token = raw[: end + 1]
        try:
            return cast(str, json.loads(token))
        except ValueError as error:
            raise ValueError(
                f"{source}: invalid double-quoted pattern (fail-closed): {token}"
            ) from error

    if raw.startswith("'"):
        chars: list[str] = []
        end = -1
        index = 1
        while index < len(raw):
            if raw[index] != "'":
                chars.append(raw[index])
                index += 1
            elif index + 1 < len(raw) and raw[index + 1] == "'":
                chars.append("'")
                index += 2
            else:
                end = index
                break
        if end == -1:
            raise fail("unterminated single-quoted pattern")
        if re.fullmatch(r"\s*(?:#.*)?", raw[end + 1 :]) is None:
            raise fail("trailing content after a quoted pattern (fail-closed)")
        return "".join(chars)

    if raw.startswith(("[", "{")):
        raise fail("unsupported list item (fail-closed)")
    for index, char in enumerate(raw):
        if char == "#" and (index == 0 or raw[index - 1].isspace()):
            return raw[:index].strip()
    return raw.strip()


def glob_to_regex(glob: str) -> re.Pattern[str]:
    parts: list[str] = []
    index = 0
    while index < len(glob):
        char = glob[index]
        if char == "*":
            if index + 1 < len(glob) and glob[index + 1] == "*":
                while index + 1 < len(glob) and glob[index + 1] == "*":
                    index += 1
                if index + 1 < len(glob) and glob[index + 1] == "/":
                    parts.append("(?:.*/)?")
                    index += 1
                else:
                    parts.append(".*")
            else:
                parts.append("[^/]*")
        elif char == "?":
            parts.append("[^/]")
        else:
            parts.append(re.escape(char))
        index += 1
    return re.compile("".join(parts), re.DOTALL)


def changed_files(base: str, cwd: Path) -> list[str]:
    merge_base = _git(["merge-base", "HEAD", base], cwd).strip()
    output = _git(["diff", "--name-only", "-z", "--no-renames", merge_base, "--"], cwd)
    return [name for name in output.split("\0") if name]


def parse_args(argv: Sequence[str]) -> Options:
    options = Options(base="origin/HEAD", config=TIERS_FILE, help=False)
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg in ("--help", "-h"):
            options.help = True
            index += 1
            continue
        match = OPTION.fullmatch(arg)
        if match is not None:
            name = match.group(1)
            inline = match.group(2)
            if inline is None:
                index += 1
                value = argv[index] if index < len(argv) else None
            else:
                value = inline
            if not value or value.startswith("--"):
                raise UsageError(f"--{name} needs a value\n\n{USAGE}")
            if name == "base":
                options.base = value
            else:
                options.config = value
            index += 1
            continue
        raise UsageError(f'unknown argument "{arg}"\n\n{USAGE}')
    return options


def first_line(text: str) -> str:
    return next((line for line in text.strip().split("\n") if line), "")


def _git(args: Sequence[str], cwd: Path) -> str:
    try:
        result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False)
    except OSError as error:
        raise GitError(str(error)) from error
    stdout = result.stdout.decode("utf-8", "replace")
    stderr = result.stderr.decode("utf-8", "replace")
    if result.returncode != 0:
        sys.stderr.write(stderr)
        raise GitError(first_line(stderr))
    return stdout


def project_root(cwd: Path) -> str:
    try:
        return _git(["rev-parse", "--show-toplevel"], cwd).strip()
    except GitError as error:
        raise RuntimeError(f"not inside a git work tree: {error}") from error


def main() -> None:
    options = parse_args(sys.argv[1:])
    if options.help:
        print(USAGE)
        return
    cwd = Path.cwd()
    root = project_root(cwd)
    configured = Path(options.config)
    table_path = configured if configured.is_absolute() else Path(root, options.config)
    if not table_path.exists():
        raise RuntimeError(
            f"{options.config} not found in {root}; "
            "copy references/risk-tiers.example.yml from the pr-risk skill there"
        )

    try:
        files = changed_files(options.base, cwd)
    except GitError as error:
        raise RuntimeError(f"cannot classify against base {options.base}: {error}") from error

    result = classify(
        files,
        load_tiers(table_path.read_bytes().decode("utf-8", "replace"), options.config),
    )
    print(result.tier)
    for tier in ("high", "medium"):
        if result.files[tier]:
            print(f"{tier}: {', '.join(result.files[tier])}")


def _run() -> None:
    try:
        main()
    except UsageError as error:
        print(f"risk.py: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    except Exception as error:
        print(f"risk.py: {error}", file=sys.stderr)
        raise SystemExit(1) from error


if __name__ == "__main__" and Path(sys.argv[0]).resolve() == Path(__file__).resolve():
    _run()
