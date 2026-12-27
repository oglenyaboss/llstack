from __future__ import annotations

import bisect
import fnmatch
import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from . import schema

Runner = Callable[[list[str]], subprocess.CompletedProcess[str]]

DEFAULT_EXCLUDED_GLOBS: tuple[str, ...] = (
    "*.lock",
    "package-lock.json",
    "pnpm-lock.yaml",
    "uv.lock",
    "bun.lock",
    "yarn.lock",
    "*.min.js",
    "*.min.css",
    "vendor/**",
    "dist/**",
    "build/**",
    "**/__pycache__/**",
)

_FIX_PATTERN = re.compile(r"(?i)\b(fix|fixed|fixes|hotfix|revert|reverted)\b")
_DAY_SECONDS = 86400


def _default_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace")


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, str):
        return value
    return str(value)


def _coerce_completed(raw: Any) -> subprocess.CompletedProcess[str]:
    if isinstance(raw, subprocess.CompletedProcess):
        return subprocess.CompletedProcess(
            args=list(raw.args) if isinstance(raw.args, (list, tuple)) else [],
            returncode=int(raw.returncode),
            stdout=_to_text(raw.stdout),
            stderr=_to_text(raw.stderr),
        )
    if isinstance(raw, (list, tuple)):
        values = list(raw)
        if len(values) >= 3:
            return subprocess.CompletedProcess(
                args=[],
                returncode=_coerce_rc(values[0]),
                stdout=_to_text(values[1]),
                stderr=_to_text(values[2]),
            )
        if len(values) == 2:
            return subprocess.CompletedProcess(
                args=[], returncode=_coerce_rc(values[0]), stdout=_to_text(values[1]), stderr=""
            )
        if len(values) == 1:
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=_to_text(values[0]), stderr=""
            )
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    if isinstance(raw, str):
        return subprocess.CompletedProcess(args=[], returncode=0, stdout=raw, stderr="")
    if isinstance(raw, Mapping):
        rc_value = raw.get("returncode", raw.get("rc", raw.get("code", 0)))
        return subprocess.CompletedProcess(
            args=[],
            returncode=_coerce_rc(rc_value),
            stdout=_to_text(raw.get("stdout", raw.get("output", ""))),
            stderr=_to_text(raw.get("stderr", raw.get("error", ""))),
        )
    if raw is None:
        return subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    rc_value = getattr(raw, "returncode", getattr(raw, "rc", 0))
    return subprocess.CompletedProcess(
        args=[],
        returncode=_coerce_rc(rc_value),
        stdout=_to_text(getattr(raw, "stdout", getattr(raw, "output", ""))),
        stderr=_to_text(getattr(raw, "stderr", "")),
    )


def _coerce_rc(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _call_runner(
    runner: Runner, argv: list[str], cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    del cwd
    return _coerce_completed(runner(argv))


def _iso_from_epoch(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _now_iso() -> str:
    return _iso_from_epoch(time.time())


def _parse_ts(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).timestamp()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if re.fullmatch(r"-?\d+(\.\d+)?", text) and len(text.lstrip("-").split(".")[0]) >= 9:
            try:
                return float(text)
            except ValueError:
                return None
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        normalized = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", normalized)
        normalized = re.sub(r"(\.\d{6})\d+", r"\1", normalized)
        if normalized.endswith(" UTC"):
            normalized = normalized[:-4].rstrip()
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            parsed = None
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).timestamp()
        for fmt in (
            "%Y-%m-%d %H:%M:%S %z",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
        ):
            try:
                parsed_dt = datetime.strptime(text, fmt)
            except ValueError:
                continue
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
            return parsed_dt.astimezone(timezone.utc).timestamp()
        return None
    return None


def _format_ts(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    epoch = _parse_ts(value)
    if epoch is None:
        return ""
    return _iso_from_epoch(epoch)


def _normalize_globs(excluded_globs: Any) -> tuple[str, ...]:
    if excluded_globs is None:
        return DEFAULT_EXCLUDED_GLOBS
    if isinstance(excluded_globs, str):
        return (excluded_globs,)
    return tuple(str(item) for item in excluded_globs)


def _segment_match(pattern_parts: tuple[str, ...], path_parts: tuple[str, ...]) -> bool:
    cache: dict[tuple[int, int], bool] = {}

    def rec(pi: int, si: int) -> bool:
        key = (pi, si)
        if key in cache:
            return cache[key]
        if pi == len(pattern_parts):
            result = si == len(path_parts)
        elif pattern_parts[pi] == "**":
            result = rec(pi + 1, si) or (si < len(path_parts) and rec(pi, si + 1))
        elif si >= len(path_parts):
            result = False
        else:
            result = fnmatch.fnmatchcase(path_parts[si], pattern_parts[pi]) and rec(pi + 1, si + 1)
        cache[key] = result
        return result

    return rec(0, 0)


def _path_matches_pattern(path: str, pattern: str) -> bool:
    pat = pattern.strip().replace("\\", "/").lstrip("/")
    if not pat:
        return False
    pat_parts = tuple(pat.split("/"))
    path_parts = tuple(path.split("/"))
    if _segment_match(pat_parts, path_parts):
        return True
    if len(pat_parts) == 1:
        return _segment_match(pat_parts, (path_parts[-1],) if path_parts else ())
    return False


def _is_excluded(path: str, globs: Sequence[str]) -> bool:
    normalized = path.replace("\\", "/").strip()
    while normalized.startswith("./"):
        normalized = normalized[2:]
    normalized = normalized.lstrip("/")
    return any(_path_matches_pattern(normalized, pattern) for pattern in globs)


def _loads_json(text: Any) -> Any:
    if isinstance(text, (list, dict)):
        return text
    if not isinstance(text, str) or not text.strip():
        return None
    try:
        loaded: Any = json.loads(text)
    except (TypeError, ValueError):
        return None
    return loaded


def _loads_json_pages(text: Any) -> list[Any]:
    loaded = _loads_json(text)
    if loaded is not None:
        return _as_list(loaded)
    if not isinstance(text, str) or not text.strip():
        return []
    items: list[Any] = []
    decoder = json.JSONDecoder()
    stripped = text.strip()
    index = 0
    while index < len(stripped):
        while index < len(stripped) and stripped[index].isspace():
            index += 1
        if index >= len(stripped):
            break
        try:
            value, end = decoder.raw_decode(stripped, index)
        except ValueError:
            break
        items.extend(_as_list(value))
        index = end
    return items


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, Mapping):
        for key in (
            "items",
            "data",
            "events",
            "nodes",
            "pull_requests",
            "pullRequests",
            "issues",
            "results",
        ):
            nested = value.get(key)
            if isinstance(nested, list):
                return list(nested)
        return [value]
    return []


def _first_value(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return ""


def _string_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _name_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("name", "login", "title", "path"):
            text = _string_value(value.get(key))
            if text:
                return text
    return _string_value(value)


def _author_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("login", "name", "user", "author"):
            nested = value.get(key)
            text = _name_value(nested)
            if text:
                return text
    return ""


def _path_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        for key in ("path", "filename", "file", "name"):
            text = _string_value(value.get(key))
            if text:
                return text
    return ""


def _sha_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, Mapping):
        nested_commit = value.get("commit")
        if isinstance(nested_commit, Mapping):
            text = _sha_value(nested_commit)
            if text:
                return text
        for key in ("oid", "sha", "id", "commit", "mergeCommitOid"):
            nested = value.get(key)
            text = _string_value(nested)
            if text:
                return text
    return ""


def _int_value(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+", value)
        if match:
            return int(match.group(0))
    return 0


def _issue_numbers(value: Any) -> list[int]:
    numbers: list[int] = []
    for item in _as_list(value) if not isinstance(value, (int, str)) else [value]:
        if isinstance(item, Mapping):
            num = _int_value(_first_value(item, "number", "id", "issue_number", "issueNumber"))
        else:
            num = _int_value(item)
        if num and num not in numbers:
            numbers.append(num)
    return numbers


def _split_qualified_issue_ref(text: str) -> tuple[str, int]:
    match = re.fullmatch(r"(?:([^/#\s]+/[^/#\s]+)#)?(\d+)", text.strip())
    if not match:
        return "", 0
    return match.group(1) or "", int(match.group(2))


def _closing_issue_repo(item: Mapping[str, Any]) -> str:
    repo_raw = item.get("repository")
    if isinstance(repo_raw, Mapping):
        owner_raw = repo_raw.get("owner")
        owner = _author_value(owner_raw) if isinstance(owner_raw, (str, Mapping)) else ""
        name = _string_value(repo_raw.get("name"))
        if owner and name:
            return f"{owner}/{name}"
        if name and "/" in name:
            return schema.normalize_repo_key(name) or name
    elif isinstance(repo_raw, str) and repo_raw.strip():
        text = repo_raw.strip()
        if "://" in text or "/" in text.rstrip(".git"):
            qualified = schema.normalize_repo_key(text)
            if qualified.count("/") == 1:
                return qualified
        elif "/" in text:
            return text.strip("/")
    for key in ("url", "html_url", "htmlUrl"):
        url = _string_value(item.get(key))
        match = re.search(r"/([^/\s]+)/([^/\s]+)/issues/\d+", url) if url else None
        if match:
            return f"{match.group(1)}/{match.group(2)}"
    return ""


def _closing_issue_refs(value: Any, slug: str) -> list[Any]:
    refs: list[Any] = []
    slug_key = (schema.normalize_repo_key(slug) or slug.strip()).lower()
    items = _as_list(value) if not isinstance(value, (int, str)) else [value]
    for item in items:
        ref: Any = None
        if isinstance(item, Mapping):
            num = _int_value(_first_value(item, "number", "id", "issue_number", "issueNumber"))
            if not num:
                continue
            other_repo = _closing_issue_repo(item)
            other_key = (schema.normalize_repo_key(other_repo) or other_repo).lower()
            if other_repo and other_key and other_key != slug_key:
                ref = f"{other_repo}#{num}"
            else:
                ref = num
        elif isinstance(item, str):
            repo_part, num = _split_qualified_issue_ref(item)
            if not num:
                continue
            repo_key_part = (schema.normalize_repo_key(repo_part) or repo_part).lower()
            ref = f"{repo_part}#{num}" if repo_part and repo_key_part != slug_key else num
        else:
            num = _int_value(item)
            if not num:
                continue
            ref = num
        if ref not in refs:
            refs.append(ref)
    return refs


def _closing_ref_tuples(value: Any) -> list[tuple[str, int]]:
    tuples: list[tuple[str, int]] = []
    items = _as_list(value) if not isinstance(value, (int, str)) else [value]
    for item in items:
        repo_part = ""
        num = 0
        if isinstance(item, Mapping):
            num = _int_value(_first_value(item, "number", "id", "issue_number", "issueNumber"))
            repo_part = _string_value(
                _first_value(item, "repo", "repository_slug", "repositorySlug")
            )
            if not repo_part:
                repo_part = _closing_issue_repo(item)
        elif isinstance(item, str):
            repo_part, num = _split_qualified_issue_ref(item)
        else:
            num = _int_value(item)
        if num and (repo_part, num) not in tuples:
            tuples.append((repo_part, num))
    return tuples


def _name_list(value: Any) -> list[str]:
    names: list[str] = []
    for item in _as_list(value):
        name = _name_value(item)
        if name and name not in names:
            names.append(name)
    return names


def _path_list(value: Any) -> list[str]:
    paths: list[str] = []
    for item in _as_list(value):
        path = _path_value(item)
        if path and path not in paths:
            paths.append(path)
    return paths


def _sha_list(value: Any) -> list[str]:
    shas: list[str] = []
    for item in _as_list(value):
        sha = _sha_value(item) if isinstance(item, Mapping) else _string_value(item)
        if sha and sha not in shas:
            shas.append(sha)
    return shas


def _event_label_name(event: Any) -> str:
    if not isinstance(event, Mapping):
        return ""
    label = event.get("label")
    if isinstance(label, Mapping):
        name = _name_value(label)
        if name:
            return name
    elif isinstance(label, str) and label:
        return label
    for key in ("label_name", "labelName", "name"):
        name = _string_value(event.get(key))
        if name:
            return name
    return ""


def _event_name(event: Any) -> str:
    if isinstance(event, str):
        return event
    if isinstance(event, Mapping):
        for key in ("event", "type", "action", "kind"):
            name = _string_value(event.get(key))
            if name:
                return name
    return ""


def _event_ts_text(event: Any) -> str:
    if isinstance(event, str):
        return _extract_ts_text(event)
    if isinstance(event, Mapping):
        for key in ("created_at", "createdAt", "ts", "time", "date", "timestamp", "at"):
            text = _format_ts(event.get(key))
            if text:
                return text
            raw = _string_value(event.get(key))
            if raw:
                extracted = _extract_ts_text(raw)
                if extracted:
                    return extracted
    return ""


def _extract_ts_text(text: str) -> str:
    if _parse_ts(text) is not None:
        return text.strip()
    match = re.search(
        r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)?",
        text,
    )
    if match and _parse_ts(match.group(0)) is not None:
        return match.group(0)
    return ""


def _actor_value(event: Any) -> str:
    if isinstance(event, Mapping):
        actor = event.get("actor")
        text = _author_value(actor)
        if text:
            return text
        for key in ("user", "author"):
            text = _author_value(event.get(key))
            if text:
                return text
    return ""


def _summarize_events(value: Any) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    reopened: list[dict[str, Any]] = []
    label_events: list[dict[str, Any]] = []
    for event in _as_list(value):
        event_name = _event_name(event)
        label_name = _event_label_name(event)
        ts_text = _event_ts_text(event)
        item: dict[str, Any] = {"event": event_name, "label": label_name, "created_at": ts_text}
        actor = _actor_value(event)
        if actor:
            item["actor"] = actor
        lowered_name = event_name.lower()
        lowered_label = label_name.lower()
        raw_text = event if isinstance(event, str) else ""
        if lowered_name == "reopened" or "reopen" in raw_text.lower():
            reopened.append(item)
        if lowered_label in ("rework", "needs-info") or (
            not label_name and ("rework" in raw_text.lower() or "needs-info" in raw_text.lower())
        ):
            if lowered_label in ("rework", "needs-info"):
                item["label"] = lowered_label
            label_events.append(item)
    return reopened, label_events


@dataclass
class _GitCommit:
    sha: str
    parents: list[str]
    ts_epoch: float
    subject: str
    files: dict[str, tuple[int, int]]


def _unquote_git_path(path: str) -> str:
    if len(path) >= 2 and path[0] == '"' and path[-1] == '"':
        inner = path[1:-1]
        if "\\" not in inner:
            return inner
        try:
            decoded = inner.encode("utf-8").decode("unicode_escape")
            return decoded.encode("latin-1").decode("utf-8")
        except (UnicodeError, ValueError):
            return path
    return path


def _normalize_numstat_path(raw_path: str) -> str:
    path = raw_path.strip()
    brace = re.search(r"\{[^}]* => ([^}]*)\}", path)
    if brace:
        prefix, suffix = path.split("{", 1)[0], path.split("}", 1)[1] if "}" in path else ""
        return _unquote_git_path(f"{prefix}{brace.group(1)}{suffix}".replace("//", "/"))
    if " => " in path:
        return _unquote_git_path(path.rsplit(" => ", 1)[-1].strip())
    return _unquote_git_path(path)


def _numstat_count(text: str) -> int:
    stripped = text.strip()
    if stripped == "-":
        return 0
    return _int_value(stripped)


def _parse_numstat_section(section: str) -> dict[str, tuple[int, int]]:
    files: dict[str, tuple[int, int]] = {}
    if "\x00" in section:
        tokens = section.split("\x00")
        index = 0
        while index < len(tokens):
            token = tokens[index].lstrip("\n")
            if not token.strip():
                index += 1
                continue
            fields = token.split("\t", 2)
            if len(fields) < 3:
                index += 1
                continue
            added = _numstat_count(fields[0])
            deleted = _numstat_count(fields[1])
            raw_path = fields[2]
            if raw_path == "":
                if index + 2 < len(tokens):
                    path = tokens[index + 2]
                    previous = files.get(path, (0, 0))
                    files[path] = (previous[0] + added, previous[1] + deleted)
                    index += 3
                else:
                    index += 1
                continue
            path = raw_path
            previous = files.get(path, (0, 0))
            files[path] = (previous[0] + added, previous[1] + deleted)
            index += 1
        return files
    for line in section.splitlines():
        if "\t" not in line:
            continue
        fields = line.split("\t", 2)
        if len(fields) < 3:
            continue
        path = _normalize_numstat_path(fields[2])
        if not path:
            continue
        added = _numstat_count(fields[0])
        deleted = _numstat_count(fields[1])
        previous = files.get(path, (0, 0))
        files[path] = (previous[0] + added, previous[1] + deleted)
    return files


def _parse_git_log(stdout: str) -> list[_GitCommit]:
    commits: list[_GitCommit] = []
    if not stdout:
        return commits
    for chunk in stdout.split("\x1e"):
        if not chunk.strip("\x00 \t\r\n"):
            continue
        header_parts = chunk.split("\x1f", 3)
        if len(header_parts) < 4:
            continue
        sha = header_parts[0].strip()
        if not sha:
            continue
        parents = header_parts[1].split() if header_parts[1].strip() else []
        try:
            ts_epoch = float(header_parts[2].strip())
        except ValueError:
            parsed = _parse_ts(header_parts[2].strip())
            ts_epoch = parsed if parsed is not None else 0.0
        rest = header_parts[3]
        separators = [pos for pos in (rest.find("\n"), rest.find("\x00")) if pos != -1]
        if separators:
            sep = min(separators)
            subject = rest[:sep].strip()
            section = rest[sep + 1 :]
        else:
            subject = rest.strip()
            section = ""
        files = _parse_numstat_section(section)
        commits.append(
            _GitCommit(sha=sha, parents=parents, ts_epoch=ts_epoch, subject=subject, files=files)
        )
    return commits


def _fetch_git_commits(
    repo_path: Path,
    runner: Runner,
    since_epoch: float | None,
    until_epoch: float | None,
) -> list[_GitCommit]:
    pretty = "--pretty=format:%x1e%H%x1f%P%x1f%ct%x1f%s"
    completed = _run_git(runner, repo_path, "log", "--all", pretty)
    if completed.returncode != 0:
        return []
    commits = _parse_git_log(completed.stdout)
    in_window = {
        commit.sha: commit
        for commit in commits
        if commit.sha
        and (since_epoch is None or commit.ts_epoch >= since_epoch)
        and (until_epoch is None or commit.ts_epoch <= until_epoch)
    }
    for commit in commits:
        if commit.sha not in in_window:
            commit.files = {}
    shas = list(in_window)
    for start in range(0, len(shas), 256):
        batch = shas[start : start + 256]
        completed = _run_git(
            runner,
            repo_path,
            "log",
            "--no-walk",
            pretty,
            "--numstat",
            "-z",
            "--cc",
            "--end-of-options",
            *batch,
        )
        if completed.returncode != 0:
            return []
        parsed = {
            parsed_commit.sha: parsed_commit for parsed_commit in _parse_git_log(completed.stdout)
        }
        if any(sha not in parsed for sha in batch):
            return []
        for sha in batch:
            in_window[sha].files = parsed[sha].files
    for commit in commits:
        if len(commit.parents) >= 2:
            if commit.sha in in_window:
                commit.files = _merge_only_files(repo_path, runner, commit)
            else:
                commit.files = {}
    return commits


def _combined_patch_path(token: str) -> str:
    text = token.strip()
    if len(text) >= 2 and text[0] == '"':
        text = _unquote_git_path(text)
    if text.startswith(("a/", "b/")):
        return text[2:]
    return text


def _parse_combined_patch(text: str, parent_count: int) -> dict[str, tuple[int, int]]:
    width = max(1, parent_count)
    all_added = "+" * width
    all_deleted = "-" * width
    result: dict[str, tuple[int, int]] = {}
    current: str | None = None
    in_hunk = False

    def ensure(path: str) -> None:
        nonlocal current
        current = path
        result.setdefault(path, (0, 0))

    for line in text.splitlines():
        if line.startswith("diff --cc "):
            rest = line[len("diff --cc ") :].strip()
            if rest:
                ensure(
                    _combined_patch_path(rest)
                    if not rest.startswith('"')
                    else _unquote_git_path(rest)
                )
            else:
                current = None
            in_hunk = False
            continue
        if current is None:
            continue
        if line.startswith("rename to "):
            ensure(_combined_patch_path(line[len("rename to ") :]))
            in_hunk = False
        elif line.startswith("+++ "):
            token = line[4:].strip()
            if token != "/dev/null":
                ensure(_combined_patch_path(token))
            in_hunk = False
        elif line.startswith("--- "):
            in_hunk = False
        elif line.startswith("@@"):
            in_hunk = True
        elif line.startswith("Binary files"):
            in_hunk = False
            result.setdefault(current, (0, 0))
        elif in_hunk and len(line) >= width:
            prefix = line[:width]
            if prefix == all_added:
                added, deleted = result[current]
                result[current] = (added + 1, deleted)
            elif prefix == all_deleted:
                added, deleted = result[current]
                result[current] = (added, deleted + 1)
    return result


def _merge_only_files(
    repo_path: Path, runner: Runner, commit: _GitCommit
) -> dict[str, tuple[int, int]]:
    fallback = commit.files
    completed = _run_git(runner, repo_path, "diff-tree", "--cc", "-p", "-r", commit.sha)
    if completed.returncode != 0:
        return fallback
    if "\x1e" in completed.stdout:
        return fallback
    return _parse_combined_patch(completed.stdout, len(commit.parents))


def _run_git(runner: Runner, repo_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    argv = ["git", "-C", str(repo_path), *args]
    try:
        return _call_runner(runner, argv, cwd=str(repo_path))
    except Exception:
        return subprocess.CompletedProcess(args=argv, returncode=1, stdout="", stderr="")


def _origin_url(repo_path: Path, runner: Runner) -> str:
    completed = _run_git(runner, repo_path, "remote", "get-url", "origin")
    url = completed.stdout.strip()
    if completed.returncode == 0 and url:
        return url.splitlines()[0].strip()
    completed = _run_git(runner, repo_path, "config", "--get", "remote.origin.url")
    url = completed.stdout.strip()
    if completed.returncode == 0 and url:
        return url.splitlines()[0].strip()
    return ""


def canonical_repo_key_for_path(
    path: Any,
    runner: Runner | None = None,
    cache: dict[str, str] | None = None,
) -> str:
    text = str(path or "").strip()
    if not text:
        return ""
    if cache is not None and text in cache:
        return cache[text]
    result = ""
    expanded = os.path.expanduser(text)
    if os.path.isabs(expanded):
        url = _origin_url(Path(expanded), runner if runner is not None else _default_runner)
        if url:
            try:
                normalized = schema.normalize_repo_key(url)
            except ValueError:
                normalized = ""
            if "/" in normalized:
                result = normalized
    if cache is not None:
        cache[text] = result
    return result


def _refs_containing(repo_path: Path, runner: Runner, sha: str) -> str:
    refs: list[str] = []
    completed = _run_git(
        runner, repo_path, "branch", "--all", "--contains", sha, "--format=%(refname:short)"
    )
    if completed.returncode == 0:
        for line in completed.stdout.splitlines():
            ref = line.strip().lstrip("*").strip()
            if ref and ref not in refs:
                refs.append(ref)
    if not refs:
        completed = _run_git(runner, repo_path, "branch", "-a", "--contains", sha)
        for line in completed.stdout.splitlines():
            ref = line.strip().lstrip("*").strip()
            if ref and ref not in refs:
                refs.append(ref)
    return ",".join(refs)


def _absolute_path(path: Path) -> Path:
    return Path(os.path.abspath(str(path)))


def _is_bare_repo(path: Path) -> bool:
    return (path / "HEAD").is_file() and (path / "objects").is_dir()


def _consider_repo(found: dict[str, Path], candidate: Path, runner: Runner, verify: bool) -> None:
    absolute = _absolute_path(candidate)
    if _is_bare_repo(absolute):
        found[str(absolute)] = absolute
        return
    if not verify:
        return
    completed = _run_git(runner, absolute, "rev-parse", "--show-toplevel")
    top = completed.stdout.strip().splitlines()[0].strip() if completed.stdout.strip() else ""
    if completed.returncode == 0 and top:
        top_path = _absolute_path(Path(top))
        found[str(top_path)] = top_path
    elif (absolute / ".git").exists():
        found[str(absolute)] = absolute


def _discover_repos(roots: list[Any], runner: Runner) -> list[Path]:
    found: dict[str, Path] = {}
    prune = {".git", "__pycache__", ".venv", "node_modules"}
    for root_input in roots:
        root = Path(str(root_input)).expanduser()
        if not root.exists():
            continue
        if root.is_file():
            root = root.parent
        _consider_repo(found, root, runner, verify=True)
        for dirpath, dirnames, _filenames in os.walk(root):
            current = Path(dirpath)
            if (current / ".git").exists() or _is_bare_repo(current):
                _consider_repo(found, current, runner, verify=True)
            dirnames[:] = sorted(name for name in dirnames if name not in prune)
    return sorted(found.values(), key=lambda item: str(item))


def _repo_filter(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value]


def _coerce_roots(repo_roots: Any) -> list[Any]:
    if repo_roots is None:
        return []
    if isinstance(repo_roots, (str, Path)):
        return [repo_roots]
    return list(repo_roots)


def collect_git(
    conn: sqlite3.Connection,
    repo_roots: Any,
    since: Any,
    until: Any,
    as_of: Any = None,
    *,
    include_repos: Any = None,
    exclude_repos: Any = None,
    excluded_globs: Any = DEFAULT_EXCLUDED_GLOBS,
    runner: Runner | None = None,
) -> None:
    active_runner: Runner = runner if runner is not None else _default_runner
    globs = _normalize_globs(excluded_globs)
    since_epoch = _parse_ts(since)
    until_epoch = _parse_ts(until)
    as_of_epoch = _parse_ts(as_of)
    upper_candidates = [epoch for epoch in (until_epoch, as_of_epoch) if epoch is not None]
    upper_epoch = max(upper_candidates) if upper_candidates else None
    updated_at = _format_ts(as_of) or _format_ts(until) or _now_iso()
    repos = _discover_repos(_coerce_roots(repo_roots), active_runner)
    for repo_path in repos:
        origin = _origin_url(repo_path, active_runner)
        repo_key = schema.normalize_repo_key(origin or str(repo_path))
        if not repo_key:
            continue
        if not schema.repo_allowed(
            repo_key, _repo_filter(include_repos), _repo_filter(exclude_repos)
        ):
            continue
        conn.execute(
            "INSERT INTO repo_checkouts (repo_key, repo_path, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(repo_key) DO UPDATE SET repo_path = excluded.repo_path, "
            "updated_at = excluded.updated_at",
            (repo_key, str(repo_path), updated_at),
        )
        commits = _fetch_git_commits(repo_path, active_runner, since_epoch, upper_epoch)
        excluded_cache: dict[str, bool] = {}
        for commit in sorted(commits, key=lambda item: (item.ts_epoch, item.sha)):
            if since_epoch is not None and commit.ts_epoch < since_epoch:
                continue
            if upper_epoch is not None and commit.ts_epoch > upper_epoch:
                continue
            changed_files: list[str] = []
            added_lines = 0
            deleted_lines = 0
            for path, (added, deleted) in commit.files.items():
                excluded = excluded_cache.get(path)
                if excluded is None:
                    excluded = _is_excluded(path, globs)
                    excluded_cache[path] = excluded
                if excluded:
                    continue
                changed_files.append(path)
                added_lines += added
                deleted_lines += deleted
            refs = _refs_containing(repo_path, active_runner, commit.sha)
            ts_text = _iso_from_epoch(commit.ts_epoch)
            conn.execute(
                "INSERT INTO git_commits (repo_key, sha, parent_shas_json, ts, subject, "
                "is_revert, changed_files_json, added_lines, deleted_lines, merge_base_refs) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(repo_key, sha) DO UPDATE SET "
                "parent_shas_json = excluded.parent_shas_json, ts = excluded.ts, "
                "subject = excluded.subject, is_revert = excluded.is_revert, "
                "changed_files_json = excluded.changed_files_json, "
                "added_lines = excluded.added_lines, deleted_lines = excluded.deleted_lines, "
                "merge_base_refs = excluded.merge_base_refs",
                (
                    repo_key,
                    commit.sha,
                    json.dumps(commit.parents),
                    ts_text,
                    schema.redact_text(commit.subject),
                    1 if commit.subject.startswith("Revert ") else 0,
                    json.dumps(changed_files),
                    added_lines,
                    deleted_lines,
                    refs,
                ),
            )
        conn.commit()
    conn.commit()


def _explicit_remote_host(text: str) -> str | None:
    if "://" in text:
        host = urlparse(text).hostname
        return host.lower() if host else ""
    if "@" in text and ":" in text:
        after_at = text.split("@", 1)[1]
        host = after_at.split(":", 1)[0].strip().lower()
        return host
    scp_match = re.match(r"^(?:[^@/\s]+@)?([^/@:\s]+):(\S.*)$", text.strip())
    if scp_match:
        host = scp_match.group(1).strip().lower()
        remote_path = scp_match.group(2).strip()
        if "/" in remote_path or remote_path.endswith(".git"):
            return host
    return None


def _slug_from_spec(spec: Any) -> str | None:
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            return None
        host = _explicit_remote_host(text)
        if host is not None and host != "github.com":
            return None
        if text.lower().startswith("github.com/"):
            text = text[len("github.com/") :]
        if "://" in text or "@" in text or text.count("/") == 1:
            normalized = schema.normalize_repo_key(text)
            if normalized.count("/") == 1:
                owner, repo = normalized.split("/", 1)
                if owner and repo and " " not in owner and " " not in repo:
                    return normalized
            return None
        return None
    if isinstance(spec, Mapping):
        for key in (
            "slug",
            "repo_slug",
            "github_repo",
            "repo",
            "repository",
            "full_name",
            "repo_key",
            "name_with_owner",
        ):
            if key in spec:
                slug = _slug_from_spec(_string_value(spec.get(key)))
                if slug:
                    return slug
        owner_raw = spec.get("owner")
        owner = _author_value(owner_raw) if isinstance(owner_raw, (str, Mapping)) else ""
        name = ""
        for key in ("name", "repo_name", "repository_name"):
            name = _string_value(spec.get(key))
            if name:
                break
        if owner and name:
            return _slug_from_spec(f"{owner}/{name}")
        return None
    for attr in ("slug", "repo_slug", "github_repo", "repo", "full_name", "repo_key"):
        value = getattr(spec, attr, None)
        if isinstance(value, str):
            slug = _slug_from_spec(value)
            if slug:
                return slug
    return None


def _coerce_repo_specs(repo_specs: Any) -> list[str]:
    if repo_specs is None:
        return []
    if isinstance(repo_specs, Mapping):
        raw_items: list[Any] = list(repo_specs.keys())
    elif isinstance(repo_specs, (str, Path)):
        raw_items = [repo_specs]
    else:
        raw_items = list(repo_specs)
    slugs: list[str] = []
    for item in raw_items:
        slug = _slug_from_spec(item)
        if slug and slug not in slugs:
            slugs.append(slug)
    return slugs


def _record_github_source(
    conn: sqlite3.Connection,
    status: str,
    when: str,
    error: str = "",
    *,
    preserve_cursor: bool = False,
) -> None:
    synced_at = when
    cursor = when
    if preserve_cursor:
        existing = conn.execute(
            "SELECT last_synced_at, cursor FROM sources "
            "WHERE host = 'github.com' AND source = 'github'"
        ).fetchone()
        if existing is not None:
            synced_at = str(existing[0])
            cursor = str(existing[1])
        else:
            synced_at = ""
            cursor = ""
    conn.execute(
        "INSERT INTO sources (host, source, status, last_synced_at, cursor, error) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(host, source) DO UPDATE SET status = excluded.status, "
        "last_synced_at = excluded.last_synced_at, cursor = excluded.cursor, "
        "error = excluded.error",
        ("github.com", "github", status, synced_at, cursor, schema.redact_text(error)[:500]),
    )
    conn.commit()


def _item_timestamps(item: Mapping[str, Any]) -> list[float]:
    epochs: list[float] = []
    for key in (
        "createdAt",
        "created_at",
        "mergedAt",
        "merged_at",
        "closedAt",
        "closed_at",
        "updatedAt",
        "updated_at",
    ):
        epoch = _parse_ts(item.get(key))
        if epoch is not None:
            epochs.append(epoch)
    return epochs


def _gh_item_in_window(
    item: Mapping[str, Any], since_epoch: float | None, until_epoch: float | None
) -> bool:
    created_epoch = _parse_ts(_first_value(item, "createdAt", "created_at"))
    updated_epoch = _parse_ts(_first_value(item, "updatedAt", "updated_at"))
    activity_epochs = [
        epoch
        for epoch in (
            updated_epoch,
            _parse_ts(_first_value(item, "mergedAt", "merged_at")),
            _parse_ts(_first_value(item, "closedAt", "closed_at")),
        )
        if epoch is not None
    ]
    if created_epoch is not None and until_epoch is not None and created_epoch >= until_epoch:
        return False
    if activity_epochs and since_epoch is not None and max(activity_epochs) < since_epoch:
        return False
    if not activity_epochs and created_epoch is None and not _item_timestamps(item):
        return True
    return True


def _fetch_gh_events(
    runner: Runner, slug: str, number: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool, str]:
    argv = ["gh", "api", f"repos/{slug}/issues/{number}/events", "--paginate"]
    try:
        completed = _call_runner(runner, argv)
    except Exception as exc:
        return [], [], False, str(exc)
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout).strip()
        return [], [], False, message or f"gh events request exited {completed.returncode}"
    reopened, label_events = _summarize_events(_loads_json_pages(completed.stdout))
    return reopened, label_events, True, ""


def _pr_row_values(
    slug: str,
    item: Mapping[str, Any],
    reopened: list[dict[str, Any]],
    label_events: list[dict[str, Any]],
) -> tuple[Any, ...]:
    number = _int_value(_first_value(item, "number", "id"))
    title = schema.redact_text(_string_value(_first_value(item, "title", "name")))
    state = _string_value(_first_value(item, "state", "status")).lower()
    author = _author_value(_first_value(item, "author", "user"))
    head_ref = _string_value(_first_value(item, "headRefName", "head_ref", "headRef"))
    if not head_ref:
        head = item.get("head")
        if isinstance(head, Mapping):
            head_ref = _string_value(head.get("ref"))
    base_ref = _string_value(_first_value(item, "baseRefName", "base_ref", "baseRef"))
    if not base_ref:
        base = item.get("base")
        if isinstance(base, Mapping):
            base_ref = _string_value(base.get("ref"))
    merge_raw = _first_value(
        item, "mergeCommit", "merge_commit", "mergeCommitSha", "merge_commit_sha"
    )
    merge_sha = _sha_value(merge_raw) if isinstance(merge_raw, (str, Mapping)) else ""
    commits_raw = _first_value(item, "commits", "commit_shas", "commitShas")
    commit_shas = _sha_list(commits_raw)
    files_raw = _first_value(item, "files", "changed_files", "changedFiles")
    changed_files = _path_list(files_raw)
    closing_raw = _first_value(
        item, "closingIssuesReferences", "closing_issues", "closingIssues", "closing_issues_json"
    )
    closing = _closing_issue_refs(closing_raw, slug)
    labels_raw = _first_value(item, "labels", "label_names")
    labels = _name_list(labels_raw)
    reviews_raw = _first_value(item, "reviews", "latestReviews")
    if isinstance(reviews_raw, list):
        review_count = len(reviews_raw)
    elif isinstance(reviews_raw, Mapping):
        nodes = reviews_raw.get("nodes")
        review_count = len(nodes) if isinstance(nodes, list) else 0
    else:
        review_count = _int_value(
            _first_value(item, "review_count", "reviewCount", "reviews_count")
        )
    created_at = _format_ts(_first_value(item, "createdAt", "created_at"))
    updated_at = _format_ts(_first_value(item, "updatedAt", "updated_at"))
    merged_at = _format_ts(_first_value(item, "mergedAt", "merged_at"))
    closed_at = _format_ts(_first_value(item, "closedAt", "closed_at"))
    url = _string_value(_first_value(item, "url", "html_url", "htmlUrl"))
    return (
        slug,
        number,
        title,
        state,
        author,
        head_ref,
        base_ref,
        merge_sha,
        json.dumps(commit_shas),
        json.dumps(changed_files),
        json.dumps(closing),
        json.dumps(labels),
        review_count,
        created_at,
        updated_at,
        merged_at,
        closed_at,
        json.dumps(reopened),
        json.dumps(label_events),
        url,
        json.dumps(schema.redact_obj(dict(item)), default=str),
    )


def _issue_row_values(
    slug: str,
    item: Mapping[str, Any],
    reopened: list[dict[str, Any]],
    label_events: list[dict[str, Any]],
) -> tuple[Any, ...]:
    number = _int_value(_first_value(item, "number", "id"))
    title = schema.redact_text(_string_value(_first_value(item, "title", "name")))
    state = _string_value(_first_value(item, "state", "status")).lower()
    author = _author_value(_first_value(item, "author", "user"))
    labels = _name_list(_first_value(item, "labels", "label_names"))
    created_at = _format_ts(_first_value(item, "createdAt", "created_at"))
    updated_at = _format_ts(_first_value(item, "updatedAt", "updated_at"))
    closed_at = _format_ts(_first_value(item, "closedAt", "closed_at"))
    url = _string_value(_first_value(item, "url", "html_url", "htmlUrl"))
    return (
        slug,
        number,
        title,
        state,
        author,
        json.dumps(labels),
        created_at,
        updated_at,
        closed_at,
        json.dumps(reopened),
        json.dumps(label_events),
        url,
        json.dumps(schema.redact_obj(dict(item)), default=str),
    )


def _gh_probe_state(runner: Runner) -> tuple[str, str]:
    version_ok = False
    version_error = ""
    version_missing = False
    try:
        version_completed = _call_runner(runner, ["gh", "--version"])
        if version_completed.returncode == 0:
            version_ok = True
        else:
            version_error = (version_completed.stderr or version_completed.stdout).strip()
            version_missing = version_completed.returncode == 127
    except Exception as exc:
        version_missing = True
        version_error = str(exc)
    auth_ok = False
    auth_error = ""
    try:
        auth_completed = _call_runner(runner, ["gh", "auth", "status"])
        if auth_completed.returncode == 0:
            auth_ok = True
        else:
            auth_error = (auth_completed.stderr or auth_completed.stdout).strip()
            auth_error = auth_error or f"gh auth status exited {auth_completed.returncode}"
    except Exception as exc:
        auth_error = str(exc)
    if auth_ok:
        return "ok", ""
    if version_missing:
        return "missing", version_error or auth_error
    if version_ok:
        return "missing", auth_error
    return "unknown", auth_error or version_error


def _graphql_items(
    runner: Runner, slug: str, kind: str, since_epoch: float | None = None
) -> tuple[list[dict[str, Any]], bool, str]:
    if "/" not in slug:
        return [], False, "invalid repository slug"
    owner, repo_name = slug.split("/", 1)
    if kind == "pullRequests":
        fields = (
            "number title state author { login } headRefName baseRefName "
            "mergeCommit { oid } commits(first: 100) { nodes { commit { oid } } "
            "pageInfo { hasNextPage endCursor } } "
            "files(first: 100) { nodes { path } pageInfo { hasNextPage endCursor } } "
            "closingIssuesReferences(first: 20) "
            "{ nodes { number url repository { name owner { login } } } } "
            "labels(first: 100) { nodes { name } } "
            "reviews(first: 100) { nodes { author { login } } } "
            "createdAt updatedAt mergedAt closedAt url"
        )
    else:
        fields = (
            "number title state author { login } "
            "labels(first: 100) { nodes { name } } createdAt updatedAt closedAt url"
        )
    query = (
        "query($owner:String!,$name:String!,$limit:Int!,$endCursor:String)"
        "{repository(owner:$owner,name:$name)"
        f"{{{kind}(first:$limit,after:$endCursor,orderBy:{{field:UPDATED_AT,direction:DESC}})"
        f"{{nodes{{{fields}}} pageInfo{{hasNextPage endCursor}} totalCount}}}}"
        "}"
    )
    collected: list[dict[str, Any]] = []
    cursor: str | None = None
    complete = False
    error = ""
    for _page in range(10000):
        argv = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={repo_name}",
            "-F",
            "limit=50" if kind == "pullRequests" else "limit=100",
        ]
        if cursor:
            argv.extend(["-f", f"endCursor={cursor}"])
        try:
            completed = _call_runner(runner, argv)
        except Exception as exc:
            error = str(exc)
            break
        if completed.returncode != 0:
            error = (completed.stderr or completed.stdout).strip() or (
                f"graphql request exited {completed.returncode}"
            )
            break
        data = _loads_json(completed.stdout)
        if not isinstance(data, Mapping):
            error = "invalid graphql response"
            break
        if data.get("errors"):
            errors = _as_list(data.get("errors"))
            first_error = errors[0] if errors else None
            error = (
                _string_value(first_error.get("message"))
                if isinstance(first_error, Mapping)
                else ""
            ) or "graphql errors"
            break
        data_map = data.get("data")
        repository = data_map.get("repository") if isinstance(data_map, Mapping) else None
        connection = repository.get(kind) if isinstance(repository, Mapping) else None
        if not isinstance(connection, Mapping):
            error = "invalid graphql response"
            break
        nodes = connection.get("nodes")
        page_nodes: list[dict[str, Any]] = []
        if isinstance(nodes, list):
            for node in nodes:
                if isinstance(node, Mapping):
                    page_dict = cast(dict[str, Any], dict(node))
                    collected.append(page_dict)
                    page_nodes.append(page_dict)
        page_info = connection.get("pageInfo")
        if not isinstance(page_info, Mapping) or not page_info.get("hasNextPage"):
            complete = True
            break
        if since_epoch is not None and page_nodes:
            epochs = [
                epoch
                for epoch in (
                    _parse_ts(_first_value(node, "updatedAt", "updated_at")) for node in page_nodes
                )
                if epoch is not None
            ]
            if len(epochs) == len(page_nodes) and epochs and max(epochs) < since_epoch:
                complete = True
                break
        next_cursor = _string_value(page_info.get("endCursor"))
        if not next_cursor or next_cursor == cursor:
            error = "graphql pagination cursor did not advance"
            break
        cursor = next_cursor
    else:
        error = "graphql pagination exceeded safety limit"
    if not complete and not error:
        error = "graphql pagination incomplete"
    return collected, complete, error


def _search_items(
    runner: Runner,
    slug: str,
    is_pr: bool,
    fields: str,
    since_epoch: float | None,
) -> tuple[list[dict[str, Any]], bool, str]:
    search = (
        f"updated:>={_iso_from_epoch(since_epoch)}"
        if since_epoch is not None
        else "updated:>1970-01-01"
    )
    argv = [
        "gh",
        "pr" if is_pr else "issue",
        "list",
        "--repo",
        slug,
        "--state",
        "all",
        "--limit",
        "1000",
        "--search",
        search,
        "--json",
        fields,
    ]
    try:
        completed = _call_runner(runner, argv)
    except Exception as exc:
        return [], False, str(exc)
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout).strip()
        return [], False, message or f"search request exited {completed.returncode}"
    return (
        [
            cast(dict[str, Any], dict(item))
            for item in _as_list(_loads_json(completed.stdout))
            if isinstance(item, Mapping)
        ],
        True,
        "",
    )


def _merge_gh_items(
    primary: list[dict[str, Any]], extras: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    seen: set[int] = set()
    merged: list[dict[str, Any]] = []
    for item in primary:
        number = _int_value(_first_value(item, "number", "id"))
        if number and number in seen:
            continue
        if number:
            seen.add(number)
        merged.append(item)
    for item in extras:
        number = _int_value(_first_value(item, "number", "id"))
        if not number or number in seen:
            continue
        seen.add(number)
        merged.append(item)
    return merged


def _fetch_rest_pr_values(
    runner: Runner, slug: str, number: int, resource: str
) -> tuple[list[str], bool, str]:
    argv = ["gh", "api", f"repos/{slug}/pulls/{number}/{resource}", "--paginate"]
    try:
        completed = _call_runner(runner, argv)
    except Exception as exc:
        return [], False, str(exc)
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout).strip()
        return [], False, message or f"rest request exited {completed.returncode}"
    items = _loads_json_pages(completed.stdout)
    if resource == "files":
        return _path_list(items), True, ""
    return _sha_list(items), True, ""


def _fetch_graphql_pr_values(
    runner: Runner, slug: str, number: int, resource: str
) -> tuple[list[str], bool, str]:
    if "/" not in slug:
        return [], False, "invalid repository slug"
    owner, repo_name = slug.split("/", 1)
    if resource == "files":
        inner = (
            "files(first: 100, after: $cursor) { nodes { path } "
            "pageInfo { hasNextPage endCursor } }"
        )
    else:
        inner = (
            "commits(first: 100, after: $cursor) { nodes { commit { oid } } "
            "pageInfo { hasNextPage endCursor } }"
        )
    query = (
        "query($owner:String!,$name:String!,$num:Int!,$cursor:String)"
        "{repository(owner:$owner,name:$name)"
        "{pullRequest(number:$num){number " + inner + "}}"
        "}"
    )
    collected: list[str] = []
    cursor: str | None = None
    complete = False
    error = ""
    for _page in range(10000):
        argv = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={query}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={repo_name}",
            "-F",
            f"num={number}",
        ]
        if cursor:
            argv.extend(["-f", f"cursor={cursor}"])
        try:
            completed = _call_runner(runner, argv)
        except Exception as exc:
            error = str(exc)
            break
        if completed.returncode != 0:
            error = (completed.stderr or completed.stdout).strip() or (
                f"graphql request exited {completed.returncode}"
            )
            break
        data = _loads_json(completed.stdout)
        if isinstance(data, list) and not data:
            complete = True
            break
        if not isinstance(data, Mapping):
            error = "invalid graphql response"
            break
        if data.get("errors"):
            errors = _as_list(data.get("errors"))
            first = errors[0] if errors else None
            error = (
                _string_value(first.get("message")) if isinstance(first, Mapping) else ""
            ) or "graphql errors"
            break
        data_map = data.get("data")
        repository = data_map.get("repository") if isinstance(data_map, Mapping) else None
        if not isinstance(repository, Mapping):
            error = "invalid graphql response"
            break
        candidates: list[Mapping[str, Any]] = []
        single = repository.get("pullRequest")
        if isinstance(single, Mapping):
            candidates.append(single)
        connection = repository.get("pullRequests")
        if isinstance(connection, Mapping):
            for node in _as_list(connection.get("nodes")):
                if isinstance(node, Mapping):
                    candidates.append(node)
        chosen: Mapping[str, Any] | None = None
        for candidate in candidates:
            if _int_value(candidate.get("number")) in (0, number):
                chosen = candidate
                break
        if chosen is None:
            error = "graphql pull request not found"
            break
        values = (
            _path_list(chosen.get(resource))
            if resource == "files"
            else _sha_list(chosen.get(resource))
        )
        for value in values:
            if value not in collected:
                collected.append(value)
        resource_map = chosen.get(resource)
        page_info = resource_map.get("pageInfo") if isinstance(resource_map, Mapping) else None
        if not isinstance(page_info, Mapping) or not page_info.get("hasNextPage"):
            complete = True
            break
        next_cursor = _string_value(page_info.get("endCursor"))
        if not next_cursor or next_cursor == cursor:
            error = "graphql pagination cursor did not advance"
            break
        cursor = next_cursor
    else:
        error = "graphql pagination exceeded safety limit"
    if not complete and not error:
        error = "graphql pagination incomplete"
    return collected, complete, error


def _expand_pr_resource(
    runner: Runner,
    slug: str,
    number: int,
    resource: str,
    initial: list[str],
    rest_cap: int,
) -> tuple[list[str], bool, str]:
    expanded = list(initial)
    rest_values, rest_ok, rest_error = _fetch_rest_pr_values(runner, slug, number, resource)
    if rest_ok:
        for value in rest_values:
            if value not in expanded:
                expanded.append(value)
        if len(rest_values) < rest_cap:
            return expanded, True, ""
        graphql_values, graphql_ok, graphql_error = _fetch_graphql_pr_values(
            runner, slug, number, resource
        )
        for value in graphql_values:
            if value not in expanded:
                expanded.append(value)
        if graphql_ok:
            return expanded, True, ""
        return expanded, False, graphql_error or rest_error
    graphql_values, graphql_ok, graphql_error = _fetch_graphql_pr_values(
        runner, slug, number, resource
    )
    for value in graphql_values:
        if value not in expanded:
            expanded.append(value)
    if graphql_ok:
        return expanded, True, ""
    return expanded, False, graphql_error or rest_error


def _page_pr_item(
    runner: Runner, slug: str, number: int, item: dict[str, Any]
) -> tuple[dict[str, Any], bool, str]:
    result = dict(item)
    complete = True
    errors: list[str] = []
    files = _path_list(_first_value(result, "files", "changed_files", "changedFiles"))
    if len(files) >= 100:
        expanded, files_ok, files_error = _expand_pr_resource(
            runner, slug, number, "files", files, 3000
        )
        if len(expanded) != len(files):
            result["files"] = [{"path": path} for path in expanded]
        if not files_ok:
            complete = False
            if files_error:
                errors.append(files_error)
    commits = _sha_list(_first_value(result, "commits", "commit_shas", "commitShas"))
    if len(commits) >= 100:
        expanded_commits, commits_ok, commits_error = _expand_pr_resource(
            runner, slug, number, "commits", commits, 250
        )
        if len(expanded_commits) != len(commits):
            result["commits"] = [{"commit": {"oid": sha}} for sha in expanded_commits]
        if not commits_ok:
            complete = False
            if commits_error:
                errors.append(commits_error)
    return result, complete, "; ".join(errors)


def _enrich_pr_item(
    runner: Runner,
    slug: str,
    number: int,
    item: dict[str, Any],
    fields: str,
) -> tuple[dict[str, Any], bool, str]:
    required_non_null = (
        ("files", "changed_files", "changedFiles"),
        ("commits", "commit_shas", "commitShas"),
        ("closingIssuesReferences", "closing_issues", "closingIssues"),
    )
    merge_group = ("mergeCommit", "merge_commit", "merge_commit_sha", "mergeCommitSha")
    is_merged = _string_value(item.get("state")).lower() == "merged" or bool(
        _first_value(item, "mergedAt", "merged_at")
    )
    has_merge_field = (
        any(key in item and item[key] is not None for key in merge_group)
        if is_merged
        else any(key in item for key in merge_group)
    )
    if has_merge_field and all(
        any(key in item and item[key] is not None for key in group) for group in required_non_null
    ):
        return item, True, ""
    argv = ["gh", "pr", "view", str(number), "--repo", slug, "--json", fields]
    try:
        completed = _call_runner(runner, argv)
    except Exception as exc:
        return item, False, str(exc) or "pr view raised"
    if completed.returncode != 0:
        message = (completed.stderr or completed.stdout).strip()
        return item, False, message or f"pr view exited {completed.returncode}"
    data = _loads_json(completed.stdout)
    if not isinstance(data, Mapping):
        return item, False, "invalid pr view response"
    merged = dict(item)
    for key, value in data.items():
        if key not in merged or merged[key] in (None, ""):
            merged[str(key)] = value
    return merged, True, ""


def _fetch_pr_details(
    runner: Runner,
    slug: str,
    number: int,
    item: dict[str, Any],
    pr_fields: str,
) -> tuple[
    int,
    dict[str, Any],
    bool,
    str,
    bool,
    str,
    list[dict[str, Any]],
    list[dict[str, Any]],
    bool,
    str,
]:
    enriched, enrich_ok, enrich_error = _enrich_pr_item(runner, slug, number, item, pr_fields)
    paged, page_ok, page_error = _page_pr_item(runner, slug, number, enriched)
    reopened, label_events, events_ok, events_error = _fetch_gh_events(runner, slug, number)
    return (
        number,
        paged,
        enrich_ok,
        enrich_error,
        page_ok,
        page_error,
        reopened,
        label_events,
        events_ok,
        events_error,
    )


def _fetch_issue_details(
    runner: Runner,
    slug: str,
    number: int,
    item: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], bool, str]:
    reopened, label_events, events_ok, events_error = _fetch_gh_events(runner, slug, number)
    return number, item, reopened, label_events, events_ok, events_error


def collect_github(
    conn: sqlite3.Connection,
    repo_specs: Any,
    since: Any,
    until: Any,
    *,
    include_repos: Any = None,
    exclude_repos: Any = None,
    runner: Runner | None = None,
    use_cache: bool | None = None,
) -> None:
    active_runner: Runner = runner if runner is not None else _default_runner
    parallel_io = runner is None
    cache_enabled = (runner is None) if use_cache is None else bool(use_cache)
    prev_source_row = conn.execute(
        "SELECT status FROM sources WHERE host = 'github.com' AND source = 'github'"
    ).fetchone()
    prev_source_ok = bool(prev_source_row and str(prev_source_row[0]) == "ok")
    since_epoch = _parse_ts(since)
    until_epoch = _parse_ts(until)
    when = _format_ts(until) or _format_ts(since) or _now_iso()
    slugs = [
        slug
        for slug in _coerce_repo_specs(repo_specs)
        if schema.repo_allowed(slug, _repo_filter(include_repos), _repo_filter(exclude_repos))
    ]
    if not slugs:
        return
    probe_state, auth_error = _gh_probe_state(active_runner)
    missing = probe_state != "ok"
    last_error = auth_error
    fetched_any = False
    partial_failure = False

    if probe_state == "missing":
        _record_github_source(conn, "missing", when, auth_error, preserve_cursor=True)
        return

    pr_fields = (
        "number,title,state,author,headRefName,baseRefName,mergeCommit,commits,files,"
        "closingIssuesReferences,labels,reviews,createdAt,mergedAt,closedAt,updatedAt,url"
    )
    pr_list_fields = (
        "number,title,state,author,headRefName,baseRefName,mergeCommit,files,"
        "closingIssuesReferences,labels,reviews,createdAt,mergedAt,closedAt,updatedAt,url"
    )
    issue_fields = "number,title,state,author,labels,createdAt,updatedAt,closedAt,url"

    for slug in slugs:
        pr_argv = [
            "gh",
            "pr",
            "list",
            "--repo",
            slug,
            "--state",
            "all",
            "--limit",
            "1000",
            "--json",
            pr_list_fields,
        ]
        pr_items: list[dict[str, Any]] = []
        pr_completed: subprocess.CompletedProcess[str] | None = None
        try:
            pr_completed = _call_runner(active_runner, pr_argv)
        except Exception as exc:
            missing = True
            partial_failure = True
            last_error = str(exc)
            pr_completed = None
        if pr_completed is not None and pr_completed.returncode != 0:
            partial_failure = True
            last_error = (pr_completed.stderr or pr_completed.stdout).strip() or last_error
            if pr_completed.returncode == 127 or probe_state != "ok":
                missing = True
        if pr_completed is not None and pr_completed.returncode == 0:
            fetched_any = True
            pr_items = [
                cast(dict[str, Any], dict(raw))
                for raw in _as_list(_loads_json(pr_completed.stdout))
                if isinstance(raw, Mapping)
            ]
        if len(pr_items) >= 1000:
            extra_pr_items, graphql_ok, graphql_error = _graphql_items(
                active_runner, slug, "pullRequests", since_epoch
            )
            if not graphql_ok:
                partial_failure = True
                if graphql_error:
                    last_error = graphql_error
            if len(extra_pr_items) <= len(pr_items):
                search_items, search_ok, search_error = _search_items(
                    active_runner, slug, True, pr_list_fields, since_epoch
                )
                if not search_ok and not graphql_ok:
                    partial_failure = True
                    if search_error:
                        last_error = search_error
                extra_pr_items = extra_pr_items + search_items
            pr_items = _merge_gh_items(pr_items, extra_pr_items)
        cached_prs: dict[int, tuple[str, str, str]] = {}
        if cache_enabled and prev_source_ok:
            for row in conn.execute(
                "SELECT number, updated_at, state, commit_shas_json FROM gh_prs WHERE repo_key = ?",
                (slug,),
            ).fetchall():
                cached_prs[int(row[0])] = (
                    str(row[1] or ""),
                    str(row[2] or "").lower(),
                    str(row[3] or "[]"),
                )
        pr_work: list[tuple[int, dict[str, Any]]] = []
        for raw_item in pr_items:
            if not isinstance(raw_item, Mapping):
                continue
            item = cast(dict[str, Any], dict(raw_item))
            if "pull_request" in item and _int_value(item.get("number")) == 0:
                continue
            if not _gh_item_in_window(item, since_epoch, until_epoch):
                continue
            number = _int_value(_first_value(item, "number", "id"))
            if not number:
                continue
            item_updated = _format_ts(_first_value(item, "updatedAt", "updated_at"))
            cached = cached_prs.get(number)
            if (
                cached is not None
                and item_updated
                and cached[0] == item_updated
                and (cached[1] != "merged" or cached[2] != "[]")
            ):
                continue
            pr_work.append((number, item))
        if parallel_io and len(pr_work) > 1:
            with ThreadPoolExecutor(max_workers=10) as pool:
                pr_results = list(
                    pool.map(
                        lambda pair, s=slug: _fetch_pr_details(
                            active_runner, s, pair[0], pair[1], pr_fields
                        ),
                        pr_work,
                    )
                )
        else:
            pr_results = [
                _fetch_pr_details(active_runner, slug, num, it, pr_fields) for num, it in pr_work
            ]
        for (
            number,
            item,
            enrich_ok,
            enrich_error,
            page_ok,
            page_error,
            reopened,
            label_events,
            events_ok,
            events_error,
        ) in pr_results:
            if not enrich_ok or not page_ok:
                partial_failure = True
                failure_error = page_error or enrich_error
                if failure_error:
                    last_error = failure_error
                existing_pr = conn.execute(
                    "SELECT changed_files_json, commit_shas_json, closing_issues_json "
                    "FROM gh_prs WHERE repo_key = ? AND number = ?",
                    (slug, number),
                ).fetchone()
                if existing_pr is not None:
                    item = dict(item)
                    item["files"] = [
                        {"path": path} for path in _path_list(_loads_json(existing_pr[0]))
                    ]
                    item["commits"] = [
                        {"commit": {"oid": sha}} for sha in _sha_list(_loads_json(existing_pr[1]))
                    ]
                    item["closingIssuesReferences"] = _loads_json(existing_pr[2])
            if not events_ok:
                partial_failure = True
                if events_error:
                    last_error = events_error
            values = _pr_row_values(slug, item, reopened, label_events)
            pr_upsert_sql = (
                "INSERT INTO gh_prs (repo_key, number, title, state, author, head_ref, base_ref, "
                "merge_commit_sha, commit_shas_json, changed_files_json, closing_issues_json, "
                "labels_json, review_count, created_at, updated_at, merged_at, closed_at, "
                "reopened_events_json, rework_label_events_json, url, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(repo_key, number) DO UPDATE SET "
                "title = excluded.title, state = excluded.state, author = excluded.author, "
                "head_ref = excluded.head_ref, base_ref = excluded.base_ref, "
                "merge_commit_sha = excluded.merge_commit_sha, "
                "commit_shas_json = excluded.commit_shas_json, "
                "changed_files_json = excluded.changed_files_json, "
                "closing_issues_json = excluded.closing_issues_json, "
                "labels_json = excluded.labels_json, review_count = excluded.review_count, "
                "created_at = excluded.created_at, updated_at = excluded.updated_at, "
                "merged_at = excluded.merged_at, closed_at = excluded.closed_at, "
                "reopened_events_json = CASE WHEN ? THEN excluded.reopened_events_json "
                "ELSE gh_prs.reopened_events_json END, "
                "rework_label_events_json = CASE WHEN ? THEN excluded.rework_label_events_json "
                "ELSE gh_prs.rework_label_events_json END, "
                "url = excluded.url, raw_json = excluded.raw_json"
            )
            conn.execute(
                pr_upsert_sql,
                values + (1 if events_ok else 0, 1 if events_ok else 0),
            )
        conn.commit()

        issue_argv = [
            "gh",
            "issue",
            "list",
            "--repo",
            slug,
            "--state",
            "all",
            "--limit",
            "1000",
            "--json",
            issue_fields,
        ]
        try:
            issue_completed = _call_runner(active_runner, issue_argv)
        except Exception as exc:
            partial_failure = True
            last_error = str(exc)
            continue
        if issue_completed.returncode != 0:
            partial_failure = True
            message = (issue_completed.stderr or issue_completed.stdout).strip()
            if message:
                last_error = message
            continue
        fetched_any = True
        issue_items = [
            cast(dict[str, Any], dict(raw))
            for raw in _as_list(_loads_json(issue_completed.stdout))
            if isinstance(raw, Mapping)
        ]
        if len(issue_items) >= 1000:
            extra_issue_items, graphql_ok, graphql_error = _graphql_items(
                active_runner, slug, "issues", since_epoch
            )
            if not graphql_ok:
                partial_failure = True
                if graphql_error:
                    last_error = graphql_error
            if len(extra_issue_items) <= len(issue_items):
                search_items, search_ok, search_error = _search_items(
                    active_runner, slug, False, issue_fields, since_epoch
                )
                if not search_ok and not graphql_ok:
                    partial_failure = True
                    if search_error:
                        last_error = search_error
                extra_issue_items = extra_issue_items + search_items
            issue_items = _merge_gh_items(issue_items, extra_issue_items)
        cached_issues: dict[int, str] = {}
        if cache_enabled and prev_source_ok:
            for row in conn.execute(
                "SELECT number, updated_at FROM gh_issues WHERE repo_key = ?",
                (slug,),
            ).fetchall():
                cached_issues[int(row[0])] = str(row[1] or "")
        issue_work: list[tuple[int, dict[str, Any]]] = []
        for raw_item in issue_items:
            if not isinstance(raw_item, Mapping):
                continue
            if "pull_request" in raw_item:
                continue
            item = cast(dict[str, Any], dict(raw_item))
            if not _gh_item_in_window(item, since_epoch, until_epoch):
                continue
            number = _int_value(_first_value(item, "number", "id"))
            if not number:
                continue
            item_updated = _format_ts(_first_value(item, "updatedAt", "updated_at"))
            if item_updated and cached_issues.get(number) == item_updated:
                continue
            issue_work.append((number, item))
        if parallel_io and len(issue_work) > 1:
            with ThreadPoolExecutor(max_workers=10) as pool:
                issue_results = list(
                    pool.map(
                        lambda pair, s=slug: _fetch_issue_details(
                            active_runner, s, pair[0], pair[1]
                        ),
                        issue_work,
                    )
                )
        else:
            issue_results = [
                _fetch_issue_details(active_runner, slug, num, it) for num, it in issue_work
            ]
        for _number, item, reopened, label_events, events_ok, events_error in issue_results:
            if not events_ok:
                partial_failure = True
                if events_error:
                    last_error = events_error
            values = _issue_row_values(slug, item, reopened, label_events)
            conn.execute(
                "INSERT INTO gh_issues (repo_key, number, title, state, author, labels_json, "
                "created_at, updated_at, closed_at, reopened_events_json, "
                "rework_label_events_json, url, raw_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(repo_key, number) DO UPDATE SET "
                "title = excluded.title, state = excluded.state, author = excluded.author, "
                "labels_json = excluded.labels_json, created_at = excluded.created_at, "
                "updated_at = excluded.updated_at, closed_at = excluded.closed_at, "
                "reopened_events_json = CASE WHEN ? THEN excluded.reopened_events_json "
                "ELSE gh_issues.reopened_events_json END, "
                "rework_label_events_json = CASE WHEN ? THEN excluded.rework_label_events_json "
                "ELSE gh_issues.rework_label_events_json END, "
                "url = excluded.url, raw_json = excluded.raw_json",
                values + (1 if events_ok else 0, 1 if events_ok else 0),
            )
        conn.commit()

    if partial_failure:
        _record_github_source(
            conn, "missing" if missing else "offline", when, last_error, preserve_cursor=True
        )
    elif fetched_any:
        _record_github_source(conn, "ok", when, "")
    elif missing:
        _record_github_source(conn, "missing", when, last_error, preserve_cursor=True)
    else:
        _record_github_source(conn, "offline", when, last_error, preserve_cursor=True)


def _empty_keep_result() -> dict[str, Any]:
    return {
        "keep_rate_7d_pct": None,
        "keep_rate_14d_pct": None,
        "mature_7d_added": 0,
        "mature_14d_added": 0,
        "immature_7d_commits": 0,
        "immature_14d_commits": 0,
    }


def _rate(numerator_added: int, churn: int) -> float | None:
    if numerator_added == 0:
        return None
    kept = max(0, numerator_added - churn)
    return 100.0 * kept / numerator_added


def _require_as_of(as_of: Any) -> float:
    epoch = _parse_ts(as_of)
    if epoch is None:
        raise ValueError("as_of is required and must be a valid timestamp")
    return epoch


def _compute_keep_rate_internal(
    repo_path: Any,
    since: Any,
    until: Any,
    as_of: Any,
    excluded_globs: Any,
    runner: Runner | None,
) -> dict[str, Any]:
    as_of_epoch = _require_as_of(as_of)
    result = _empty_keep_result()
    result["_churn_7d"] = 0
    result["_churn_14d"] = 0
    path = Path(str(repo_path))
    if not path.exists():
        result["status"] = "checkout_missing"
        return result
    active_runner: Runner = runner if runner is not None else _default_runner
    globs = _normalize_globs(excluded_globs)
    since_epoch = _parse_ts(since)
    until_epoch = _parse_ts(until)
    upper_candidates = [epoch for epoch in (until_epoch, as_of_epoch) if epoch is not None]
    upper_epoch = max(upper_candidates) if upper_candidates else None
    commits = _fetch_git_commits(path, active_runner, since_epoch, upper_epoch)
    by_sha: dict[str, _GitCommit] = {commit.sha: commit for commit in commits}
    excluded_cache: dict[str, bool] = {}
    filtered_by_sha: dict[str, dict[str, tuple[int, int]]] = {}
    for commit in commits:
        filtered: dict[str, tuple[int, int]] = {}
        for file_path, counts in commit.files.items():
            excluded = excluded_cache.get(file_path)
            if excluded is None:
                excluded = _is_excluded(file_path, globs)
                excluded_cache[file_path] = excluded
            if not excluded:
                filtered[file_path] = counts
        filtered_by_sha[commit.sha] = filtered
    children_sets: dict[str, set[str]] = {}
    for commit in commits:
        for parent in commit.parents:
            children_sets.setdefault(parent, set()).add(commit.sha)
    children: dict[str, list[str]] = {
        parent: list(childs) for parent, childs in children_sets.items()
    }
    cohort = [
        commit
        for commit in commits
        if (since_epoch is None or commit.ts_epoch >= since_epoch)
        and (until_epoch is None or commit.ts_epoch < until_epoch)
    ]
    cohort.sort(key=lambda item: (item.ts_epoch, item.sha))
    cohort_paths: set[str] = set()
    for cohort_commit in cohort:
        for file_path, (added_count, _deleted_count) in filtered_by_sha.get(
            cohort_commit.sha, {}
        ).items():
            if added_count > 0:
                cohort_paths.add(file_path)
    deletion_by_sha: dict[str, dict[str, tuple[int, int]]] = {
        sha: {
            file_path: counts for file_path, counts in filtered.items() if file_path in cohort_paths
        }
        for sha, filtered in filtered_by_sha.items()
    }
    mature_added = {7: 0, 14: 0}
    churn = {7: 0, 14: 0}
    immature = {7: 0, 14: 0}
    for commit in cohort:
        mature_by_days = {
            days: commit.ts_epoch <= as_of_epoch - days * _DAY_SECONDS for days in (7, 14)
        }
        for days in (7, 14):
            if not mature_by_days[days]:
                immature[days] += 1
        if not (mature_by_days[7] or mature_by_days[14]):
            continue
        added_by_file = {
            file_path: added
            for file_path, (added, _deleted) in filtered_by_sha.get(commit.sha, {}).items()
            if added > 0
        }
        for days in (7, 14):
            if mature_by_days[days]:
                mature_added[days] += sum(added_by_file.values())
        if not added_by_file:
            continue
        descendants: set[str] = set()
        stack = list(children.get(commit.sha, []))
        while stack:
            current_sha = stack.pop()
            if current_sha in descendants:
                continue
            if current_sha not in by_sha:
                continue
            descendants.add(current_sha)
            stack.extend(children.get(current_sha, []))
        deleted_by_days: dict[int, dict[str, int]] = {7: {}, 14: {}}
        for descendant_sha in descendants:
            descendant = by_sha[descendant_sha]
            delta = descendant.ts_epoch - commit.ts_epoch
            if delta <= 0 or delta > 14 * _DAY_SECONDS:
                continue
            descendant_files = deletion_by_sha.get(descendant_sha, {})
            if not descendant_files:
                continue
            horizons = (7, 14) if delta <= 7 * _DAY_SECONDS else (14,)
            for file_path, (_added, deleted) in descendant_files.items():
                if deleted == 0 or file_path not in added_by_file:
                    continue
                for days in horizons:
                    by_file = deleted_by_days[days]
                    by_file[file_path] = by_file.get(file_path, 0) + deleted
        for days in (7, 14):
            if not mature_by_days[days]:
                continue
            deleted_by_file = deleted_by_days[days]
            churn[days] += sum(
                min(added, deleted_by_file.get(file_path, 0))
                for file_path, added in added_by_file.items()
            )
    for days in (7, 14):
        result[f"mature_{days}d_added"] = mature_added[days]
        result[f"immature_{days}d_commits"] = immature[days]
        result[f"_churn_{days}d"] = churn[days]
        result[f"keep_rate_{days}d_pct"] = _rate(mature_added[days], churn[days])
    return result


def _public_keep_result(internal: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        "keep_rate_7d_pct": internal.get("keep_rate_7d_pct"),
        "keep_rate_14d_pct": internal.get("keep_rate_14d_pct"),
        "mature_7d_added": int(internal.get("mature_7d_added", 0)),
        "mature_14d_added": int(internal.get("mature_14d_added", 0)),
        "immature_7d_commits": int(internal.get("immature_7d_commits", 0)),
        "immature_14d_commits": int(internal.get("immature_14d_commits", 0)),
    }
    if internal.get("status"):
        result["status"] = str(internal["status"])
    return result


def compute_keep_rate(
    repo_path: Any,
    since: Any,
    until: Any,
    as_of: Any = None,
    *,
    excluded_globs: Any = DEFAULT_EXCLUDED_GLOBS,
    runner: Runner | None = None,
) -> dict[str, Any]:
    internal = _compute_keep_rate_internal(repo_path, since, until, as_of, excluded_globs, runner)
    return _public_keep_result(internal)


def compute_keep_rate_from_db(
    conn: sqlite3.Connection,
    since: Any,
    until: Any,
    as_of: Any = None,
    *,
    excluded_globs: Any = DEFAULT_EXCLUDED_GLOBS,
    runner: Runner | None = None,
) -> dict[str, Any]:
    _require_as_of(as_of)
    rows = conn.execute(
        "SELECT repo_key, repo_path FROM repo_checkouts ORDER BY repo_key"
    ).fetchall()
    if not rows:
        result = _empty_keep_result()
        result["status"] = "checkout_missing"
        return result
    totals: dict[str, int] = {
        "mature_7d_added": 0,
        "mature_14d_added": 0,
        "immature_7d_commits": 0,
        "immature_14d_commits": 0,
        "_churn_7d": 0,
        "_churn_14d": 0,
    }
    missing_any = False
    computed_any = False
    for row in rows:
        repo_path = row[1]
        internal = _compute_keep_rate_internal(
            repo_path, since, until, as_of, excluded_globs, runner
        )
        if internal.get("status") == "checkout_missing":
            missing_any = True
            continue
        computed_any = True
        for key in totals:
            totals[key] += int(internal.get(key, 0))
    if not computed_any:
        result = _empty_keep_result()
        result["status"] = "checkout_missing"
        return result
    result = {
        "keep_rate_7d_pct": _rate(totals["mature_7d_added"], totals["_churn_7d"]),
        "keep_rate_14d_pct": _rate(totals["mature_14d_added"], totals["_churn_14d"]),
        "mature_7d_added": totals["mature_7d_added"],
        "mature_14d_added": totals["mature_14d_added"],
        "immature_7d_commits": totals["immature_7d_commits"],
        "immature_14d_commits": totals["immature_14d_commits"],
    }
    if missing_any:
        result["status"] = "checkout_missing"
    return result


def _candidate_in_window(
    ts_text: str, since_epoch: float | None, until_epoch: float | None
) -> bool:
    epoch = _parse_ts(ts_text)
    if epoch is None:
        return True
    if since_epoch is not None and epoch < since_epoch:
        return False
    return not (until_epoch is not None and epoch >= until_epoch)


def _first_ts_text(*values: Any) -> str:
    for value in values:
        text = _format_ts(value)
        if text:
            return text
    return ""


def _stored_list(value: Any) -> list[Any]:
    loaded = _loads_json(value)
    return _as_list(loaded)


def _epoch_in_window(
    epoch: float | None, since_epoch: float | None, until_epoch: float | None
) -> bool:
    if epoch is None:
        return True
    if since_epoch is not None and epoch < since_epoch:
        return False
    return not (until_epoch is not None and epoch >= until_epoch)


def _reopened_timestamps(
    events_json: Any, since_epoch: float | None, until_epoch: float | None
) -> list[tuple[float | None, str]]:
    results: list[tuple[float | None, str]] = []
    seen: set[tuple[float | None, str]] = set()
    for event in _stored_list(events_json):
        if isinstance(event, str):
            if "reopen" not in event.lower():
                continue
        elif isinstance(event, Mapping):
            name = _event_name(event).lower()
            if name and "reopen" not in name:
                continue
        epoch = _parse_ts(_event_ts_text(event))
        if not _epoch_in_window(epoch, since_epoch, until_epoch):
            continue
        ts_text = _event_ts_text(event)
        key = (epoch, ts_text)
        if key in seen:
            continue
        seen.add(key)
        results.append(key)
    results.sort(key=lambda item: (item[0] is None, item[0] or 0.0, item[1]))
    return results


def _rework_label_timestamps(
    events_json: Any, since_epoch: float | None, until_epoch: float | None
) -> list[tuple[float | None, str]]:
    matching: list[tuple[float | None, str, str]] = []
    for event in _stored_list(events_json):
        if isinstance(event, str):
            lowered = event.lower()
            if "rework" not in lowered:
                continue
            event_name = lowered
        elif isinstance(event, Mapping):
            label_name = _event_label_name(event).lower()
            if label_name != "rework":
                continue
            event_name = _event_name(event).lower()
        else:
            continue
        epoch = _parse_ts(_event_ts_text(event))
        matching.append((epoch, _event_ts_text(event), event_name))
    matching.sort(key=lambda item: (item[0] is None, item[0] or 0.0, item[1], item[2]))
    episodes: list[tuple[float | None, str]] = []
    in_episode = False
    for epoch, ts_text, event_name in matching:
        is_unlabel = (
            event_name in ("unlabeled", "unlabelled", "unlabel", "unlabeled_label")
            or "unlabeled" in event_name
            or "unlabelled" in event_name
        )
        if is_unlabel:
            if in_episode:
                in_episode = False
            else:
                episodes.append((epoch, ts_text))
        elif not in_episode:
            episodes.append((epoch, ts_text))
            in_episode = True
    return [
        episode for episode in episodes if _epoch_in_window(episode[0], since_epoch, until_epoch)
    ]


def _reopened_info(events_json: Any) -> tuple[bool, str]:
    timestamps = _reopened_timestamps(events_json, None, None)
    if not timestamps:
        return False, ""
    return True, timestamps[0][1]


def _rework_event_info(events_json: Any) -> tuple[bool, str]:
    timestamps = _rework_label_timestamps(events_json, None, None)
    if not timestamps:
        return False, ""
    return True, timestamps[0][1]


def _labels_indicate_rework(labels_json: Any) -> bool:
    return any(name.lower() == "rework" for name in _name_list(_loads_json(labels_json)))


def _references_closing_issue(subject: str, closing_refs: Any, repo_key: str = "") -> bool:
    if isinstance(closing_refs, (int, str)):
        refs_input: Any = [closing_refs]
    else:
        refs_input = closing_refs
    refs = _closing_ref_tuples(refs_input)
    if not refs:
        return False
    normalized_repo = schema.normalize_repo_key(repo_key) or repo_key.strip()
    normalized_key = normalized_repo.lower()
    bare_pattern = r"(?:^|[^A-Za-z0-9_/-])#(\d+)\b"
    for ref_repo, number in refs:
        ref_key = (schema.normalize_repo_key(ref_repo) or ref_repo).lower() if ref_repo else ""
        is_same_repo = not ref_repo or not normalized_key or ref_key == normalized_key
        patterns: list[str] = []
        if is_same_repo:
            patterns.append(bare_pattern)
            if normalized_repo:
                prefix = (
                    r"(?:^|[^A-Za-z0-9_-])" if "/" in normalized_repo else r"(?:^|[^A-Za-z0-9_/-])"
                )
                patterns.append(rf"(?i){prefix}{re.escape(normalized_repo)}#(\d+)\b")
            if ref_repo:
                patterns.append(rf"(?i)(?:^|[^A-Za-z0-9_-]){re.escape(ref_repo)}#(\d+)\b")
        else:
            patterns.append(rf"(?i)(?:^|[^A-Za-z0-9_-]){re.escape(ref_repo)}#(\d+)\b")
        for pattern in patterns:
            for match in re.finditer(pattern, subject):
                if int(match.group(1)) == number:
                    return True
    return False


def find_implicit_rework_candidates(
    conn: sqlite3.Connection,
    since: Any,
    until: Any,
    *,
    as_of: Any = None,
    excluded_globs: Any = DEFAULT_EXCLUDED_GLOBS,
) -> list[dict[str, Any]]:
    globs = _normalize_globs(excluded_globs)
    since_epoch = _parse_ts(since)
    until_epoch = _parse_ts(until)
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()

    def add(kind: str, repo_key: str, summary: str, ts_text: str, evidence_ids: list[str]) -> None:
        if not _candidate_in_window(ts_text, since_epoch, until_epoch):
            return
        key = (kind, repo_key, ts_text, tuple(evidence_ids))
        if key in seen:
            return
        seen.add(key)
        candidates.append(
            {
                "kind": kind,
                "repo_key": repo_key,
                "summary": schema.redact_text(summary),
                "ts": ts_text,
                "evidence_ids": list(evidence_ids),
            }
        )

    pr_rows = conn.execute(
        "SELECT repo_key, number, title, state, merge_commit_sha, changed_files_json, "
        "closing_issues_json, labels_json, created_at, updated_at, merged_at, closed_at, "
        "reopened_events_json, rework_label_events_json FROM gh_prs "
        "ORDER BY repo_key, number"
    ).fetchall()
    issue_rows = conn.execute(
        "SELECT repo_key, number, title, state, labels_json, created_at, updated_at, "
        "closed_at, reopened_events_json, rework_label_events_json FROM gh_issues "
        "ORDER BY repo_key, number"
    ).fetchall()
    commit_rows = conn.execute(
        "SELECT repo_key, sha, ts, subject, is_revert, changed_files_json FROM git_commits "
        "ORDER BY ts, sha"
    ).fetchall()

    excluded_cache: dict[str, bool] = {}

    def path_excluded(path: str) -> bool:
        cached = excluded_cache.get(path)
        if cached is None:
            cached = _is_excluded(path, globs)
            excluded_cache[path] = cached
        return cached

    commits_by_repo: dict[str, list[tuple[tuple[Any, ...], frozenset[str]]]] = {}
    commit_times_by_repo: dict[str, list[float]] = {}
    timed_commits_by_repo: dict[str, list[tuple[float, tuple[Any, ...], frozenset[str]]]] = {}
    for row in commit_rows:
        raw_repo = str(row[0])
        normalized_commit_repo = schema.normalize_repo_key(raw_repo) or raw_repo
        epoch = _parse_ts(row[2])
        if epoch is not None:
            file_set = frozenset(
                path for path in _path_list(_loads_json(row[5])) if not path_excluded(path)
            )
            timed_commits_by_repo.setdefault(normalized_commit_repo, []).append(
                (epoch, tuple(row), file_set)
            )
    for normalized_repo, timed in timed_commits_by_repo.items():
        timed.sort(key=lambda item: (item[0], _string_value(item[1][1])))
        commit_times_by_repo[normalized_repo] = [epoch for epoch, _row, _files in timed]
        commits_by_repo[normalized_repo] = [(row, files) for _epoch, row, files in timed]

    for row in pr_rows:
        repo_key = str(row[0])
        number = _int_value(row[1])
        title = _string_value(row[2])
        state = _string_value(row[3]).lower()
        merge_commit_sha = _string_value(row[4])
        labels_json = row[7]
        created_at = _string_value(row[8])
        updated_at = _string_value(row[9])
        merged_at = _string_value(row[10])
        closed_at = _string_value(row[11])
        is_merged = state == "merged" or bool(merged_at)
        if (
            (state == "closed" or (not state and closed_at))
            and not merged_at
            and not merge_commit_sha
        ):
            ts_text = _first_ts_text(closed_at, updated_at, created_at)
            summary = (
                f"Closed unmerged PR #{number}: {title}"
                if title
                else (f"Closed unmerged PR #{number}")
            )
            add("closed_unmerged_pr", repo_key, summary, ts_text, [f"pr:{repo_key}#{number}"])

        active_rework = _labels_indicate_rework(labels_json)
        rework_episodes = _rework_label_timestamps(row[13], since_epoch, until_epoch)
        if rework_episodes:
            for _episode_epoch, episode_ts in rework_episodes:
                ts_text = episode_ts or _first_ts_text(updated_at, created_at, merged_at, closed_at)
                summary = (
                    f"Rework label episode on PR #{number}: {title}"
                    if title
                    else (f"Rework label episode on PR #{number}")
                )
                add(
                    "rework_label_episode",
                    repo_key,
                    summary,
                    ts_text,
                    [f"pr:{repo_key}#{number}"],
                )
        elif active_rework and not _rework_label_timestamps(row[13], None, None):
            ts_text = _first_ts_text(updated_at, created_at, merged_at, closed_at)
            summary = (
                f"Rework label episode on PR #{number}: {title}"
                if title
                else (f"Rework label episode on PR #{number}")
            )
            add(
                "rework_label_episode",
                repo_key,
                summary,
                ts_text,
                [f"pr:{repo_key}#{number}"],
            )

        if not is_merged or not merged_at:
            continue
        merged_epoch = _parse_ts(merged_at)
        if merged_epoch is None:
            continue
        pr_files = {path for path in _path_list(_loads_json(row[5])) if not path_excluded(path)}
        if not pr_files:
            continue
        if since_epoch is not None and merged_epoch < since_epoch - 72 * 3600:
            continue
        if until_epoch is not None and merged_epoch >= until_epoch:
            continue
        closing_refs = _loads_json(row[6])
        normalized_pr_repo = schema.normalize_repo_key(repo_key) or repo_key
        commit_times = commit_times_by_repo.get(normalized_pr_repo, [])
        start_index = bisect.bisect_right(commit_times, merged_epoch)
        end_limit = merged_epoch + 72 * 3600
        if until_epoch is not None:
            end_limit = min(end_limit, until_epoch)
        end_index = bisect.bisect_right(commit_times, end_limit)
        for commit_row, commit_files in commits_by_repo.get(normalized_pr_repo, [])[
            start_index:end_index
        ]:
            sha = _string_value(commit_row[1])
            if merge_commit_sha and sha == merge_commit_sha:
                continue
            commit_ts_text = _string_value(commit_row[2])
            subject = _string_value(commit_row[3])
            if not pr_files.intersection(commit_files):
                continue
            if _FIX_PATTERN.search(subject) or _references_closing_issue(
                subject, closing_refs, repo_key
            ):
                summary = f"Post-merge fix commit for PR #{number}: {subject}"
                add(
                    "post_merge_fix_72h",
                    repo_key,
                    summary,
                    commit_ts_text,
                    [f"pr:{repo_key}#{number}", f"commit:{sha}"],
                )

    for row in issue_rows:
        repo_key = str(row[0])
        number = _int_value(row[1])
        title = _string_value(row[2])
        labels_json = row[4]
        created_at = _string_value(row[5])
        updated_at = _string_value(row[6])
        for _reopened_epoch, reopened_ts in _reopened_timestamps(row[8], since_epoch, until_epoch):
            ts_text = reopened_ts or _first_ts_text(updated_at, created_at)
            summary = (
                f"Issue #{number} reopened: {title}" if title else (f"Issue #{number} reopened")
            )
            add(
                "reopened_issue",
                repo_key,
                summary,
                ts_text,
                [f"issue:{repo_key}#{number}"],
            )
        active_rework = _labels_indicate_rework(labels_json)
        rework_episodes = _rework_label_timestamps(row[9], since_epoch, until_epoch)
        if rework_episodes:
            for _episode_epoch, episode_ts in rework_episodes:
                ts_text = episode_ts or _first_ts_text(updated_at, created_at)
                summary = (
                    f"Rework label episode on issue #{number}: {title}"
                    if title
                    else (f"Rework label episode on issue #{number}")
                )
                add(
                    "rework_label_episode",
                    repo_key,
                    summary,
                    ts_text,
                    [f"issue:{repo_key}#{number}"],
                )
        elif active_rework and not _rework_label_timestamps(row[9], None, None):
            ts_text = _first_ts_text(updated_at, created_at)
            summary = (
                f"Rework label episode on issue #{number}: {title}"
                if title
                else (f"Rework label episode on issue #{number}")
            )
            add(
                "rework_label_episode",
                repo_key,
                summary,
                ts_text,
                [f"issue:{repo_key}#{number}"],
            )

    for row in commit_rows:
        repo_key = str(row[0])
        sha = _string_value(row[1])
        ts_text = _string_value(row[2])
        subject = _string_value(row[3])
        is_revert = (
            bool(_int_value(row[4]))
            or subject.startswith("Revert ")
            or bool(re.match(r"(?i)revert\b", subject.strip()))
        )
        if is_revert:
            summary = f"Revert commit {sha}: {subject}" if subject else f"Revert commit {sha}"
            add("revert_commit", repo_key, summary, ts_text, [f"commit:{sha}"])

    candidates.sort(
        key=lambda item: (
            _parse_ts(item["ts"]) or 0.0,
            str(item["ts"]),
            str(item["kind"]),
            str(item["repo_key"]),
            ",".join(item["evidence_ids"]),
            str(item["summary"]),
        )
    )
    return candidates
