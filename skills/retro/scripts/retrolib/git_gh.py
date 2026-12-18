from __future__ import annotations

import fnmatch
import inspect
import json
import os
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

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
    return subprocess.run(argv, capture_output=True, text=True)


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
    func = cast(Any, runner)
    try:
        signature = inspect.signature(runner)
    except (TypeError, ValueError):
        return _coerce_completed(func(argv))
    params = list(signature.parameters.values())
    positional = [
        param
        for param in params
        if param.kind
        in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_var_positional = any(param.kind == inspect.Parameter.VAR_POSITIONAL for param in params)
    has_cwd = "cwd" in signature.parameters
    if has_cwd and cwd is not None and len(positional) <= 1:
        raw: Any = func(argv, cwd=cwd)
    elif len(positional) >= 2:
        raw = func(argv, cwd)
    elif len(positional) == 1:
        raw = func(argv)
    elif has_var_positional:
        raw = func(*argv)
    elif has_cwd:
        raw = func(argv, cwd=cwd)
    else:
        raw = func(argv)
    return _coerce_completed(raw)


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


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return list(value)
    if isinstance(value, Mapping):
        for key in (
            "items",
            "data",
            "events",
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


def _normalize_numstat_path(raw_path: str) -> str:
    path = raw_path.strip()
    brace = re.search(r"\{[^}]* => ([^}]*)\}", path)
    if brace:
        prefix, suffix = path.split("{", 1)[0], path.split("}", 1)[1] if "}" in path else ""
        return f"{prefix}{brace.group(1)}{suffix}".replace("//", "/")
    if " => " in path:
        return path.rsplit(" => ", 1)[-1].strip()
    return path


def _parse_git_log(stdout: str) -> list[_GitCommit]:
    commits: list[_GitCommit] = []
    if not stdout:
        return commits
    chunks = stdout.split("\x1e")
    for chunk in chunks:
        stripped = chunk.lstrip("\n")
        if not stripped.strip():
            continue
        lines = stripped.splitlines()
        if not lines:
            continue
        header_parts = lines[0].split("\x1f")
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
        subject = "\x1f".join(header_parts[3:]).strip()
        files: dict[str, tuple[int, int]] = {}
        for line in lines[1:]:
            if "\t" not in line:
                continue
            fields = line.split("\t", 2)
            if len(fields) < 3:
                continue
            added_text, deleted_text, raw_path = fields
            added = 0 if added_text.strip() == "-" else _int_value(added_text)
            deleted = 0 if deleted_text.strip() == "-" else _int_value(deleted_text)
            path = _normalize_numstat_path(raw_path)
            if not path:
                continue
            previous = files.get(path, (0, 0))
            files[path] = (previous[0] + added, previous[1] + deleted)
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
    argv = [
        "git",
        "-C",
        str(repo_path),
        "log",
        "--all",
        "--pretty=format:%x1e%H%x1f%P%x1f%ct%x1f%s",
        "--numstat",
    ]
    if since_epoch is not None:
        argv.append(f"--since={_iso_from_epoch(since_epoch - 2 * _DAY_SECONDS)}")
    if until_epoch is not None:
        argv.append(f"--until={_iso_from_epoch(until_epoch + 2 * _DAY_SECONDS)}")
    try:
        completed = _call_runner(runner, argv, cwd=str(repo_path))
    except Exception:
        return []
    if completed.returncode != 0:
        return []
    return _parse_git_log(completed.stdout)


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
        for commit in sorted(commits, key=lambda item: (item.ts_epoch, item.sha)):
            if since_epoch is not None and commit.ts_epoch < since_epoch:
                continue
            if upper_epoch is not None and commit.ts_epoch > upper_epoch:
                continue
            changed_files: list[str] = []
            added_lines = 0
            deleted_lines = 0
            for path, (added, deleted) in commit.files.items():
                if _is_excluded(path, globs):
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
                    commit.subject,
                    1 if commit.subject.startswith("Revert ") else 0,
                    json.dumps(changed_files),
                    added_lines,
                    deleted_lines,
                    refs,
                ),
            )
        conn.commit()
    conn.commit()


def _slug_from_spec(spec: Any) -> str | None:
    if isinstance(spec, str):
        text = spec.strip()
        if not text:
            return None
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
    conn: sqlite3.Connection, status: str, when: str, error: str = ""
) -> None:
    conn.execute(
        "INSERT INTO sources (host, source, status, last_synced_at, cursor, error) "
        "VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(host, source) DO UPDATE SET status = excluded.status, "
        "last_synced_at = excluded.last_synced_at, cursor = excluded.cursor, "
        "error = excluded.error",
        ("github.com", "github", status, when, when, schema.redact_text(error)[:500]),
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
    epochs = _item_timestamps(item)
    if not epochs:
        return True
    return any(
        (since_epoch is None or epoch >= since_epoch)
        and (until_epoch is None or epoch <= until_epoch)
        for epoch in epochs
    )


def _fetch_gh_events(
    runner: Runner, slug: str, number: int
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    argv = ["gh", "api", f"repos/{slug}/issues/{number}/events", "--paginate"]
    try:
        completed = _call_runner(runner, argv)
    except Exception:
        return [], []
    if completed.returncode != 0:
        return [], []
    return _summarize_events(_loads_json(completed.stdout))


def _pr_row_values(
    slug: str,
    item: Mapping[str, Any],
    reopened: list[dict[str, Any]],
    label_events: list[dict[str, Any]],
) -> tuple[Any, ...]:
    number = _int_value(_first_value(item, "number", "id"))
    title = _string_value(_first_value(item, "title", "name"))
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
    closing = _issue_numbers(closing_raw)
    labels_raw = _first_value(item, "labels", "label_names")
    labels = _name_list(labels_raw)
    reviews_raw = _first_value(item, "reviews", "latestReviews")
    if isinstance(reviews_raw, list):
        review_count = len(reviews_raw)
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
    title = _string_value(_first_value(item, "title", "name"))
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


def _enrich_pr_item(
    runner: Runner,
    slug: str,
    number: int,
    item: dict[str, Any],
    fields: str,
) -> dict[str, Any]:
    groups = (
        ("files", "changed_files", "changedFiles"),
        ("commits", "commit_shas", "commitShas"),
        ("mergeCommit", "merge_commit", "merge_commit_sha", "mergeCommitSha"),
        ("closingIssuesReferences", "closing_issues", "closingIssues"),
    )
    if all(any(key in item and item[key] is not None for key in group) for group in groups):
        return item
    argv = ["gh", "pr", "view", str(number), "--repo", slug, "--json", fields]
    try:
        completed = _call_runner(runner, argv)
    except Exception:
        return item
    if completed.returncode != 0:
        return item
    data = _loads_json(completed.stdout)
    if not isinstance(data, Mapping):
        return item
    merged = dict(item)
    for key, value in data.items():
        if key not in merged or merged[key] in (None, ""):
            merged[str(key)] = value
    return merged


def collect_github(
    conn: sqlite3.Connection,
    repo_specs: Any,
    since: Any,
    until: Any,
    *,
    include_repos: Any = None,
    exclude_repos: Any = None,
    runner: Runner | None = None,
) -> None:
    active_runner: Runner = runner if runner is not None else _default_runner
    since_epoch = _parse_ts(since)
    until_epoch = _parse_ts(until)
    when = _format_ts(until) or _format_ts(since) or _now_iso()
    slugs = [
        slug
        for slug in _coerce_repo_specs(repo_specs)
        if schema.repo_allowed(slug, _repo_filter(include_repos), _repo_filter(exclude_repos))
    ]
    probe_state, auth_error = _gh_probe_state(active_runner)
    missing = probe_state != "ok"
    last_error = auth_error
    fetched_any = False

    if probe_state == "missing":
        _record_github_source(conn, "missing", when, auth_error)
        return
    if not slugs:
        return

    pr_fields = (
        "number,title,state,author,headRefName,baseRefName,mergeCommit,commits,files,"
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
            pr_fields,
        ]
        try:
            pr_completed = _call_runner(active_runner, pr_argv)
        except Exception as exc:
            missing = True
            last_error = str(exc)
            continue
        if pr_completed.returncode != 0:
            last_error = (pr_completed.stderr or pr_completed.stdout).strip() or last_error
            if pr_completed.returncode == 127 or probe_state != "ok":
                missing = True
            continue
        fetched_any = True
        for raw_item in _as_list(_loads_json(pr_completed.stdout)):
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
            item = _enrich_pr_item(active_runner, slug, number, item, pr_fields)
            reopened, label_events = _fetch_gh_events(active_runner, slug, number)
            values = _pr_row_values(slug, item, reopened, label_events)
            conn.execute(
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
                "reopened_events_json = excluded.reopened_events_json, "
                "rework_label_events_json = excluded.rework_label_events_json, "
                "url = excluded.url, raw_json = excluded.raw_json",
                values,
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
            last_error = str(exc)
            continue
        if issue_completed.returncode != 0:
            message = (issue_completed.stderr or issue_completed.stdout).strip()
            if message:
                last_error = message
            continue
        fetched_any = True
        for raw_item in _as_list(_loads_json(issue_completed.stdout)):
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
            reopened, label_events = _fetch_gh_events(active_runner, slug, number)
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
                "reopened_events_json = excluded.reopened_events_json, "
                "rework_label_events_json = excluded.rework_label_events_json, "
                "url = excluded.url, raw_json = excluded.raw_json",
                values,
            )
        conn.commit()

    if fetched_any:
        _record_github_source(conn, "ok", when, "")
    elif missing:
        _record_github_source(conn, "missing", when, last_error)
    else:
        _record_github_source(conn, "offline", when, last_error)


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


def _compute_keep_rate_internal(
    repo_path: Any,
    since: Any,
    until: Any,
    as_of: Any,
    excluded_globs: Any,
    runner: Runner | None,
) -> dict[str, Any]:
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
    as_of_epoch = _parse_ts(as_of)
    fetch_candidates = [epoch for epoch in (until_epoch, as_of_epoch) if epoch is not None]
    fetch_until = (max(fetch_candidates) + 14 * _DAY_SECONDS) if fetch_candidates else None
    commits = _fetch_git_commits(path, active_runner, since_epoch, fetch_until)
    by_sha: dict[str, _GitCommit] = {commit.sha: commit for commit in commits}
    children: dict[str, list[str]] = {}
    for commit in commits:
        for parent in commit.parents:
            bucket = children.setdefault(parent, [])
            if commit.sha not in bucket:
                bucket.append(commit.sha)
    cohort = [
        commit
        for commit in commits
        if (since_epoch is None or commit.ts_epoch >= since_epoch)
        and (until_epoch is None or commit.ts_epoch < until_epoch)
    ]
    cohort.sort(key=lambda item: (item.ts_epoch, item.sha))
    effective_as_of = as_of_epoch if as_of_epoch is not None else float("inf")
    for days in (7, 14):
        window = days * _DAY_SECONDS
        mature_added = 0
        churn_total = 0
        immature = 0
        for commit in cohort:
            if commit.ts_epoch > effective_as_of - window:
                immature += 1
                continue
            descendants: set[str] = set()
            stack = list(children.get(commit.sha, []))
            while stack:
                current_sha = stack.pop()
                if current_sha in descendants:
                    continue
                current = by_sha.get(current_sha)
                if current is None:
                    continue
                descendants.add(current_sha)
                stack.extend(children.get(current_sha, []))
            deleted_by_file: dict[str, int] = {}
            for descendant_sha in descendants:
                descendant = by_sha[descendant_sha]
                if not (commit.ts_epoch < descendant.ts_epoch <= commit.ts_epoch + window):
                    continue
                for file_path, (_added, deleted) in descendant.files.items():
                    if _is_excluded(file_path, globs):
                        continue
                    deleted_by_file[file_path] = deleted_by_file.get(file_path, 0) + deleted
            for file_path, (added, _deleted) in commit.files.items():
                if _is_excluded(file_path, globs) or added == 0:
                    continue
                mature_added += added
                churn_total += min(added, deleted_by_file.get(file_path, 0))
        result[f"mature_{days}d_added"] = mature_added
        result[f"immature_{days}d_commits"] = immature
        result[f"_churn_{days}d"] = churn_total
        result[f"keep_rate_{days}d_pct"] = _rate(mature_added, churn_total)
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


def _reopened_info(events_json: Any) -> tuple[bool, str]:
    loaded = _loads_json(events_json)
    if isinstance(loaded, bool):
        return loaded, ""
    if isinstance(loaded, (int, float)) and loaded:
        return True, ""
    events = _stored_list(events_json)
    if not events:
        return False, ""
    ts_text = ""
    for event in events:
        candidate = _event_ts_text(event)
        if candidate and (not ts_text or candidate < ts_text):
            ts_text = candidate
        if isinstance(event, Mapping) and _event_name(event).lower() == "reopened":
            return True, ts_text
        if isinstance(event, str) and "reopen" in event.lower():
            return True, ts_text
    return bool(events), ts_text


def _rework_event_info(events_json: Any) -> tuple[bool, str]:
    events = _stored_list(events_json)
    if not events:
        return False, ""
    ts_text = ""
    saw_label_info = False
    indicates = False
    for event in events:
        candidate = _event_ts_text(event)
        if candidate and (not ts_text or candidate < ts_text):
            ts_text = candidate
        if isinstance(event, str):
            lowered = event.lower()
            if "rework" in lowered or "needs-info" in lowered:
                saw_label_info = True
                if "rework" in lowered:
                    indicates = True
            continue
        if isinstance(event, Mapping):
            label_name = _event_label_name(event).lower()
            event_name = _event_name(event).lower()
            if label_name:
                saw_label_info = True
                if label_name == "rework":
                    indicates = True
            elif event_name in ("labeled", "unlabeled", "labelled", "unlabelled"):
                saw_label_info = True
            raw_label = event.get("label")
            if isinstance(raw_label, str) and raw_label.lower() in ("rework", "needs-info"):
                saw_label_info = True
                if raw_label.lower() == "rework":
                    indicates = True
    if not saw_label_info:
        indicates = True
    return indicates, ts_text


def _labels_indicate_rework(labels_json: Any) -> bool:
    return any(name.lower() == "rework" for name in _name_list(_loads_json(labels_json)))


def _references_closing_issue(subject: str, closing_numbers: Sequence[int]) -> bool:
    for number in closing_numbers:
        if re.search(rf"#{number}\b", subject):
            return True
        if re.search(rf"(?i)\bissue\s+#?{number}\b", subject):
            return True
        if re.search(
            rf"(?i)\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\b[^0-9]{{0,24}}\b{number}\b",
            subject,
        ):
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
                "summary": summary,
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

    commits_by_repo: dict[str, list[tuple[Any, ...]]] = {}
    for row in commit_rows:
        commits_by_repo.setdefault(str(row[0]), []).append(tuple(row))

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
        event_rework, event_ts = _rework_event_info(row[13])
        if active_rework or event_rework:
            ts_text = event_ts or _first_ts_text(updated_at, created_at, merged_at, closed_at)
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
        pr_files = {
            path for path in _path_list(_loads_json(row[5])) if not _is_excluded(path, globs)
        }
        if not pr_files:
            continue
        closing_numbers = _issue_numbers(_loads_json(row[6]))
        normalized_pr_repo = schema.normalize_repo_key(repo_key) or repo_key
        for commit_row in commits_by_repo.get(repo_key, []):
            commit_repo = str(commit_row[0])
            if (schema.normalize_repo_key(commit_repo) or commit_repo) != normalized_pr_repo:
                continue
            sha = _string_value(commit_row[1])
            if merge_commit_sha and sha == merge_commit_sha:
                continue
            commit_ts_text = _string_value(commit_row[2])
            commit_epoch = _parse_ts(commit_ts_text)
            if commit_epoch is None:
                continue
            if not (merged_epoch < commit_epoch <= merged_epoch + 72 * 3600):
                continue
            subject = _string_value(commit_row[3])
            commit_files = {
                path
                for path in _path_list(_loads_json(commit_row[5]))
                if not _is_excluded(path, globs)
            }
            if not pr_files.intersection(commit_files):
                continue
            if _FIX_PATTERN.search(subject) or _references_closing_issue(subject, closing_numbers):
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
        reopened, reopened_ts = _reopened_info(row[8])
        if reopened:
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
        event_rework, event_ts = _rework_event_info(row[9])
        if active_rework or event_rework:
            ts_text = event_ts or _first_ts_text(updated_at, created_at)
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
