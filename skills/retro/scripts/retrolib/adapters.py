from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
from collections.abc import Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import quote

from . import schema
from .store import (
    coerce_since,
    default_host,
    format_ts,
    parse_ts,
    repo_candidates,
    repo_is_allowed,
)

_COUNTER_KEYS = ("corrupt_lines", "skipped_symlinks", "files_read", "filtered_records")
_T = TypeVar("_T")
_UUID_IN_NAME = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27,}")
_STRIP_TAGS = (
    re.compile(r"<ADDITIONAL_METADATA>.*?</ADDITIONAL_METADATA>", re.DOTALL),
    re.compile(r"<USER_SETTINGS_CHANGE>.*?</USER_SETTINGS_CHANGE>", re.DOTALL),
    re.compile(r"</?USER_REQUEST>", re.DOTALL),
)


def _result(status: str = "ok", error: str = "") -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": status,
        "error": error,
        "counters": {key: 0 for key in _COUNTER_KEYS},
        "hd_events": [],
        "hd_reviews": [],
        "retro_log_entries": [],
        "lead_sessions": [],
        "lead_turns": [],
        "usage_entries": [],
    }
    return result


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _hash_id(canonical: str, occurrence: int) -> str:
    return hashlib.sha256(f"{canonical}:{occurrence}".encode()).hexdigest()


def _bump(result: dict[str, Any], key: str) -> None:
    counters = result["counters"]
    counters[key] = int(counters.get(key, 0)) + 1


def _as_str(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def _first_str(row: Mapping[str, Any], keys: Iterable[str]) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _first_present(row: Mapping[str, Any], keys: Iterable[str]) -> Any:
    for key in keys:
        if key in row and row[key] is not None and row[key] != "":
            return row[key]
    return None


def _text_from_content(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, Mapping):
        for key in ("text", "content", "value", "input_text", "output_text"):
            if key in content:
                return _text_from_content(content[key])
        return ""
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping):
                item_type = _as_str(item.get("type"))
                if item_type in ("toolCall", "tool_call", "function_call", "tool_use"):
                    continue
                text = _text_from_content(item)
                if text:
                    parts.append(text)
            elif isinstance(item, str):
                parts.append(item)
        return "".join(parts)
    return ""


def _tool_call_count(content: Any, message: Mapping[str, Any]) -> int:
    count = 0
    calls = message.get("tool_calls") or message.get("toolCalls")
    if isinstance(calls, list):
        count += len(calls)
    if isinstance(content, list):
        for item in content:
            if isinstance(item, Mapping):
                item_type = _as_str(item.get("type"))
                if item_type in (
                    "toolCall",
                    "tool_call",
                    "function_call",
                    "functionCall",
                    "tool_use",
                    "tool",
                ):
                    count += 1
    return count


def _tokens(entry: Mapping[str, Any]) -> dict[str, int]:
    nested: dict[str, Any] = {}
    for key in ("usage", "tokens", "token_usage", "last_token_usage"):
        value = entry.get(key)
        if isinstance(value, Mapping):
            nested.update({str(k): v for k, v in value.items()})
    cache = nested.get("cache")
    if isinstance(cache, Mapping):
        for key, value in cache.items():
            nested.setdefault(f"cache_{key}", value)

    def pick(*keys: str) -> int:
        for key in keys:
            for source in (entry, nested):
                if key in source:
                    raw = source[key]
                    if isinstance(raw, bool):
                        return 1 if raw else 0
                    if isinstance(raw, (int, float)):
                        return int(raw)
                    if isinstance(raw, str) and raw.strip().lstrip("-").isdigit():
                        return int(raw.strip())
        return 0

    return {
        "input_tokens": pick(
            "input_tokens", "inputTokens", "input", "prompt_tokens", "promptTokens"
        ),
        "output_tokens": pick(
            "output_tokens", "outputTokens", "output", "completion_tokens", "completionTokens"
        ),
        "cache_read_tokens": pick(
            "cache_read_tokens",
            "cacheReadTokens",
            "cacheRead",
            "cache_read",
            "cached_input_tokens",
            "cachedTokens",
            "cache",
        ),
        "cache_write_tokens": pick(
            "cache_write_tokens",
            "cacheWriteTokens",
            "cacheWrite",
            "cache_write",
            "cache_write_input_tokens",
        ),
    }


def _cost(entry: Mapping[str, Any]) -> float | None:
    for key in ("cost_usd", "costUsd", "cost"):
        value = entry.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, Mapping):
            for sub in ("total", "cost_usd", "amount", "usd"):
                sub_val = value.get(sub)
                if isinstance(sub_val, (int, float)) and not isinstance(sub_val, bool):
                    return float(sub_val)
        if isinstance(value, str):
            try:
                return float(value)
            except ValueError:
                continue
    usage = entry.get("usage")
    if isinstance(usage, Mapping):
        return _cost(usage)
    return None


def _model_of(row: Mapping[str, Any]) -> str:
    value = row.get("model")
    if isinstance(value, str) and value:
        return value
    if isinstance(value, Mapping):
        return _first_str(value, ("id", "modelID", "modelId", "name"))
    return _first_str(row, ("modelId", "model_id", "modelID"))


def _repo_candidates_from(row: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for key in (
        "repo_key",
        "repo",
        "repository",
        "project",
        "repo_root",
        "repoRoot",
        "root",
        "cwd",
        "directory",
        "workspace",
        "worktree",
    ):
        value = row.get(key)
        if isinstance(value, str) and value:
            values.append(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, str) and item:
                    values.append(item)
                elif isinstance(item, Mapping):
                    text = _first_str(item, ("path", "uri", "url", "cwd"))
                    if text:
                        values.append(text)
    return values


def _repo_allowed_values(
    values: list[str], include_repos: list[str], exclude_repos: list[str]
) -> bool:
    if not values:
        return repo_is_allowed("", include_repos, exclude_repos)
    expanded: list[str] = []
    for value in values:
        expanded.extend(repo_candidates(value))
    if exclude_repos and any(not schema.repo_allowed(c, None, exclude_repos) for c in expanded):
        return False
    if include_repos:
        return any(schema.repo_allowed(c, include_repos, None) for c in expanded)
    return True


def _since_ok(ts_value: Any, since: datetime | None) -> bool:
    if since is None:
        return True
    moment = parse_ts(ts_value)
    if moment is None:
        return True
    return moment >= since


def _walk_jsonl(root: Path) -> tuple[list[Path], int]:
    files: list[Path] = []
    skipped = 0
    if root.is_symlink():
        return [], 1
    if root.is_file():
        if root.is_symlink():
            return [], 1
        if root.suffix == ".jsonl":
            return [root], 0
        return [], 0
    if not root.is_dir():
        return [], 0
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        kept_dirs: list[str] = []
        for dirname in dirnames:
            dir_full = Path(dirpath) / dirname
            if dir_full.is_symlink():
                skipped += 1
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs
        for filename in sorted(filenames):
            if not filename.endswith(".jsonl"):
                continue
            full = Path(dirpath) / filename
            if full.is_symlink():
                skipped += 1
                continue
            files.append(full)
    return sorted(files), skipped


def _read_jsonl(path: Path, result: dict[str, Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    _bump(result, "files_read")
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        _bump(result, "corrupt_lines")
        return records
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            parsed: Any = json.loads(line)
        except ValueError:
            _bump(result, "corrupt_lines")
            continue
        if isinstance(parsed, dict):
            records.append({str(k): v for k, v in parsed.items()})
        else:
            _bump(result, "corrupt_lines")
    return records


def _resolve(
    arg: Any,
    kwargs: Mapping[str, Any],
    path_key: str,
    default: Callable[[], Path],
) -> tuple[Path | None, dict[str, Any]]:
    cfg: dict[str, Any] = {}
    value: Any = None
    config_arg = kwargs.get("config")
    if isinstance(arg, Mapping):
        cfg = {str(k): v for k, v in arg.items()}
    elif isinstance(config_arg, Mapping):
        cfg = {str(k): v for k, v in config_arg.items()}
    if isinstance(arg, (str, Path, os.PathLike)):
        value = arg
    if value is None:
        for key in (path_key, "path", "root", "base", "dir", "directory"):
            if key in kwargs:
                value = kwargs[key]
                break
    if value is None and cfg:
        paths = cfg.get("paths")
        if isinstance(paths, Mapping):
            value = paths.get(path_key)
        if value is None:
            value = cfg.get(path_key)
    if value is None:
        return default(), cfg
    if isinstance(value, (list, tuple)):
        return None, cfg
    return Path(os.path.expanduser(str(value))), cfg


def _resolve_filters(
    kwargs: Mapping[str, Any], cfg: Mapping[str, Any]
) -> tuple[str, list[str], list[str], Any, Any]:
    host_value = kwargs.get("host") or cfg.get("host") or cfg.get("hostname")
    host = str(host_value) if host_value else default_host()
    include_raw = kwargs.get("include_repos", cfg.get("include_repos", cfg.get("include", [])))
    exclude_raw = kwargs.get("exclude_repos", cfg.get("exclude_repos", cfg.get("exclude", [])))
    include = [str(x) for x in include_raw] if isinstance(include_raw, (list, tuple)) else []
    exclude = [str(x) for x in exclude_raw] if isinstance(exclude_raw, (list, tuple)) else []
    since = kwargs.get("since")
    lookback = kwargs.get("lookback_since")
    return host, include, exclude, since, lookback


def _default_hd_cache() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME")
    base = Path(cache) if cache else Path.home() / ".cache"
    return base / "herdr-delegate"


def _default_pi_sessions() -> Path:
    return Path.home() / ".pi" / "agent" / "sessions"


def _default_agy_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def _default_codex_dir() -> Path:
    return Path.home() / ".codex" / "sessions"


def _default_opencode_db() -> Path:
    data = os.environ.get("XDG_DATA_HOME")
    base = Path(data) if data else Path.home() / ".local" / "share"
    return base / "opencode" / "opencode.db"


def _default_retro_log_paths() -> list[Path]:
    data = os.environ.get("XDG_DATA_HOME")
    base = Path(data) if data else Path.home() / ".local" / "share"
    paths = [base / "llstack" / "retro-log.jsonl"]
    legacy = Path.home() / ".local" / "share" / "llstack" / "retro-log.jsonl"
    if str(legacy) not in {str(p) for p in paths}:
        paths.append(legacy)
    return paths


def _is_hd_pi_path(path: Path) -> bool:
    parts = path.parts
    return any(
        parts[index] == "sessions" and index + 2 < len(parts) and parts[index + 2] == "pi-sessions"
        for index in range(len(parts))
    )


def _session_id_from_filename(path: Path) -> str:
    stem = path.stem
    match = _UUID_IN_NAME.search(stem)
    if match:
        return match.group(0)
    if "_" in stem:
        return stem.rsplit("_", 1)[-1] or stem
    return stem


def _session_id_from_pi_header(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for header_line, line in enumerate(handle):
                if header_line >= 50:
                    break
                if not line.strip():
                    continue
                try:
                    parsed: Any = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(parsed, dict):
                    continue
                session_id = _first_str(
                    parsed,
                    ("session_id", "sessionId", "sessionID", "session_uuid", "session"),
                )
                if _as_str(parsed.get("type")) == "session":
                    header_id = _first_str(parsed, ("id",)) or session_id
                    return header_id or _session_id_from_filename(path)
                if session_id:
                    return session_id
    except OSError:
        return _session_id_from_filename(path)
    return _session_id_from_filename(path)


def _known_hd_session_ids(kwargs: Mapping[str, Any]) -> set[str]:
    ids: set[str] = set()
    for key in ("hd_session_ids", "known_hd_session_ids", "hd_worker_session_ids"):
        value = kwargs.get(key)
        if isinstance(value, (list, tuple, set, frozenset)):
            ids.update(str(item) for item in value if item)
        elif isinstance(value, str) and value:
            ids.add(value)
    return ids


def _parse_pi_file(
    path: Path,
    *,
    host: str,
    include_repos: list[str],
    exclude_repos: list[str],
    since: datetime | None,
    source_override: str | None,
    forced_role: str | None,
    result: dict[str, Any],
    known_hd_session_ids: set[str] | None = None,
) -> None:
    records = _read_jsonl(path, result)
    session_id = ""
    cwd = ""
    repo_values: list[str] = []
    started = ""
    ended = ""
    current_model = ""
    first_user_text: str | None = None
    assistant_count = 0
    tool_calls = 0
    compactions = 0
    models: list[str] = []
    all_turns: list[dict[str, Any]] = []
    all_usages: list[dict[str, Any]] = []

    for index, record in enumerate(records):
        rtype = _as_str(record.get("type"))
        ts_value = _first_present(record, ("timestamp", "ts", "time", "created_at"))
        ts_text = format_ts(ts_value) if ts_value is not None else ""
        if ts_text:
            if not started:
                started = ts_text
            ended = ts_text
        if rtype == "session":
            if not session_id:
                session_id = _first_str(record, ("id", "session_id", "sessionId"))
            cwd = cwd or _first_str(record, ("cwd", "directory", "dir"))
            repo_values = _repo_candidates_from(record) or repo_values
            if "repo" in record or "repo_key" in record or "project" in record:
                repo_values = _repo_candidates_from(record)
            continue
        if not session_id:
            candidate = _first_str(record, ("session_id", "sessionId", "session_uuid", "session"))
            if candidate:
                session_id = candidate
        if not cwd:
            cwd = _first_str(record, ("cwd", "directory"))
        if rtype == "model_change":
            current_model = _first_str(record, ("modelId", "model", "model_id")) or current_model
            if current_model and current_model not in models:
                models.append(current_model)
            continue
        if "compact" in rtype:
            compactions += 1
            continue
        message_raw = record.get("message")
        message: Mapping[str, Any] | None = None
        if isinstance(message_raw, Mapping):
            message = message_raw
        elif "role" in record or rtype in ("user", "assistant"):
            message = record
        if message is None:
            continue
        role_msg = _as_str(
            message.get("role")
            or (rtype if rtype in ("user", "assistant") else message.get("type"))
        )
        msg_ts_raw = ts_value
        if msg_ts_raw is None:
            msg_ts_raw = message.get("timestamp") or message.get("ts")
        msg_ts = format_ts(msg_ts_raw) if msg_ts_raw is not None else ts_text
        entry_id = _first_str(record, ("entry_id", "entryId", "id", "uuid", "message_id"))
        if not entry_id:
            entry_id = _first_str(message, ("id", "responseId", "response_id"))
        if not entry_id:
            entry_id = f"entry-{index}"
        content = message.get("content")
        text = _text_from_content(content)
        if not text:
            text = _text_from_content(message.get("text")) or _as_str(record.get("text"))
        if role_msg == "user":
            if first_user_text is None:
                first_user_text = text
            gate = "hd checked your turn" in text.lower()
            all_turns.append(
                {
                    "turn_id": entry_id,
                    "ts": msg_ts,
                    "role": "user",
                    "excerpt": text,
                    "is_gate_feedback": 1 if gate else 0,
                }
            )
        elif role_msg == "assistant":
            assistant_count += 1
            tool_calls += _tool_call_count(content, message)
            model = _model_of(message) or _model_of(record) or current_model
            if model and model not in models:
                models.append(model)
            usage_raw = message.get("usage") if isinstance(message.get("usage"), Mapping) else {}
            token_source: dict[str, Any] = dict(usage_raw) if usage_raw else {}
            token_source.update({str(k): v for k, v in record.items() if k not in token_source})
            token_source["usage"] = message.get("usage") or token_source.get("usage")
            toks = _tokens(token_source)
            cost_value = _cost(message)
            if cost_value is None:
                cost_value = _cost(record)
            source_name = source_override or "pi_session"
            raw_summary: dict[str, Any] = {
                "id": entry_id,
                "type": "message",
                "message": {
                    "role": "assistant",
                    "model": model,
                    "usage": message.get("usage")
                    if isinstance(message.get("usage"), Mapping)
                    else {},
                },
            }
            all_usages.append(
                {
                    "session_id": session_id,
                    "entry_id": entry_id,
                    "source": source_name,
                    "harness": "pi",
                    "role": "",
                    "ts": msg_ts,
                    "model": model,
                    "input_tokens": toks["input_tokens"],
                    "output_tokens": toks["output_tokens"],
                    "cache_read_tokens": toks["cache_read_tokens"],
                    "cache_write_tokens": toks["cache_write_tokens"],
                    "cost_usd": cost_value,
                    "priced": 1 if cost_value is not None else 0,
                    "raw": raw_summary,
                }
            )

    if not session_id:
        session_id = _session_id_from_filename(path)
    for usage in all_usages:
        if not usage.get("session_id"):
            usage["session_id"] = session_id
    if forced_role:
        role = forced_role
    elif (
        known_hd_session_ids
        and session_id in known_hd_session_ids
        or (
            _is_hd_pi_path(path)
            or first_user_text is not None
            and (
                ("Goal:" in first_user_text and "Context:" in first_user_text)
                or "OUTPUT_FILE:" in first_user_text
            )
            or cwd
            and (
                "/.cache/herdr-delegate/" in cwd.replace("\\", "/")
                or "/worktrees/" in cwd.replace("\\", "/")
                or "/-wt-" in cwd.replace("\\", "/")
                or cwd.replace("\\", "/").rstrip("/").endswith("/worktrees")
            )
        )
    ):
        role = "hd_worker"
    elif assistant_count == 0:
        role = "smoke"
    else:
        role = "lead"
    if not repo_values and cwd:
        repo_values = [cwd]
    if not _repo_allowed_values(repo_values, include_repos, exclude_repos):
        _bump(result, "filtered_records")
        return
    repo_key = repo_values[0] if repo_values else ""
    for usage in all_usages:
        usage["role"] = role
        usage["repo_key"] = repo_key
        usage["host"] = host
    turns = [t for t in all_turns if _since_ok(t.get("ts"), since)]
    usages = [u for u in all_usages if _since_ok(u.get("ts"), since)]
    if since is not None and not turns and not usages:
        session_moment_ok = _since_ok(started, since) and (
            parse_ts(started) is not None or parse_ts(ended) is not None
        )
        if not session_moment_ok:
            return
    human_turns = sum(
        1 for turn in turns if turn.get("role") == "user" and not turn.get("is_gate_feedback")
    )
    aggregate_tokens: dict[str, int] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    total_cost: float | None = None
    kept_models: list[str] = []
    for usage in usages:
        for key in aggregate_tokens:
            aggregate_tokens[key] += int(usage.get(key) or 0)
        cost_val = usage.get("cost_usd")
        if isinstance(cost_val, (int, float)):
            total_cost = (total_cost or 0.0) + float(cost_val)
        model_val = _as_str(usage.get("model"))
        if model_val and model_val not in kept_models:
            kept_models.append(model_val)
    session_models = kept_models if since is not None else models
    if not session_models:
        session_models = kept_models
    result["lead_sessions"].append(
        {
            "host": host,
            "harness": "pi",
            "session_id": session_id,
            "role": role,
            "repo_key": repo_key,
            "project": cwd,
            "cwd": cwd,
            "started_at": started,
            "ended_at": ended,
            "models": session_models,
            "tokens": aggregate_tokens,
            "cost_usd": total_cost,
            "compactions": compactions,
            "human_turns": human_turns,
            "tool_calls": tool_calls,
            "raw": {"id": session_id, "cwd": cwd, "role": role},
        }
    )
    for turn in turns:
        result["lead_turns"].append(
            {
                "host": host,
                "harness": "pi",
                "session_id": session_id,
                "turn_id": turn["turn_id"],
                "ts": turn.get("ts", ""),
                "role": turn.get("role", "user"),
                "repo_key": repo_key,
                "excerpt": turn.get("excerpt", ""),
                "is_gate_feedback": turn.get("is_gate_feedback", 0),
            }
        )
    result["usage_entries"].extend(usages)


def parse_pi(arg: Any = None, **kwargs: Any) -> dict[str, Any]:
    root, cfg = _resolve(arg, kwargs, "pi_sessions", _default_pi_sessions)
    host, include, exclude, since_raw, lookback_raw = _resolve_filters(kwargs, cfg)
    since = coerce_since(lookback_raw if lookback_raw is not None else since_raw)
    result = _result()
    if root is None or not root.exists():
        result["status"] = "missing"
        result["error"] = "pi sessions missing"
        return result
    files, skipped = _walk_jsonl(root)
    result["counters"]["skipped_symlinks"] += skipped
    known_ids = _known_hd_session_ids(kwargs)
    for path in files:
        _parse_pi_file(
            path,
            host=host,
            include_repos=include,
            exclude_repos=exclude,
            since=since,
            source_override=None,
            forced_role=None,
            result=result,
            known_hd_session_ids=known_ids or None,
        )
    return result


def _usage_rows_from_attempts(
    record: Mapping[str, Any],
    *,
    host: str,
    repo_values: list[str],
    event_id: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    repo_key = repo_values[0] if repo_values else ""
    attempts_raw = record.get("attempts")
    attempt_lists: list[tuple[int, Mapping[str, Any]]] = []
    if isinstance(attempts_raw, list):
        for idx, item in enumerate(attempts_raw):
            if isinstance(item, Mapping):
                attempt_lists.append((idx, item))
    direct = record.get("usage_entries")
    if isinstance(direct, list):
        for idx, item in enumerate(direct):
            if isinstance(item, Mapping):
                attempt_lists.append((idx, item))
    harness = _first_str(record, ("harness", "agent")) or "pi"
    record_ts = format_ts(_first_present(record, ("ts", "timestamp")))
    record_model = _model_of(record)
    ask_id = _first_str(record, ("ask_id", "askId")) or event_id
    rec_session = _first_str(record, ("session_uuid", "session_id", "sessionId", "session"))

    def emit(
        entry: Mapping[str, Any],
        attempt_idx: int,
        sub_idx: int,
        attempt: Mapping[str, Any],
        use_attempt_fallback: bool = True,
    ) -> None:
        session_id = _first_str(entry, ("session_id", "sessionId", "session_uuid", "session"))
        if not session_id:
            session_id = _first_str(attempt, ("session_id", "sessionId", "session_uuid", "session"))
        if not session_id:
            session_id = rec_session or event_id
        entry_id = _first_str(
            entry, ("entry_id", "entryId", "id", "uuid", "message_id", "messageId")
        )
        if not entry_id:
            entry_id = _first_str(attempt, ("entry_id", "entryId", "id"))
        if not entry_id:
            entry_id = f"attempt{attempt_idx}-{sub_idx}"
        ts_text = format_ts(_first_present(entry, ("ts", "timestamp", "time")))
        if not ts_text:
            ts_text = format_ts(_first_present(attempt, ("ts", "timestamp", "time"))) or record_ts
        model = _model_of(entry) or _model_of(attempt) or record_model
        toks = _tokens(entry)
        if use_attempt_fallback and not any(toks.values()):
            toks = _tokens(attempt)
        cost_value = _cost(entry)
        if use_attempt_fallback and cost_value is None:
            cost_value = _cost(attempt)
        rows.append(
            {
                "host": host,
                "session_id": session_id,
                "entry_id": entry_id,
                "source": "hd_journal",
                "harness": harness,
                "role": "hd_worker",
                "repo_key": repo_key,
                "ts": ts_text,
                "model": model,
                "input_tokens": toks["input_tokens"],
                "output_tokens": toks["output_tokens"],
                "cache_read_tokens": toks["cache_read_tokens"],
                "cache_write_tokens": toks["cache_write_tokens"],
                "cost_usd": cost_value,
                "priced": 1 if cost_value is not None else 0,
                "ask_id": _first_str(entry, ("ask_id",))
                or _first_str(attempt, ("ask_id",))
                or ask_id,
                "raw": {"entry_id": entry_id, "session_id": session_id, "model": model},
            }
        )

    for attempt_idx, attempt in attempt_lists:
        subs = None
        for key in ("usage_entries", "entries", "usageEntries"):
            value = attempt.get(key)
            if isinstance(value, list):
                subs = value
                break
        if subs is not None:
            for sub_idx, sub in enumerate(subs):
                if isinstance(sub, Mapping):
                    emit(sub, attempt_idx, sub_idx, attempt, use_attempt_fallback=False)
        elif attempt is record or any(
            key in attempt for key in ("entry_id", "id", "model", "usage", "input_tokens", "input")
        ):
            is_direct = (
                attempt_lists
                and record.get("usage_entries") is not None
                and "attempts" not in record
            )
            if (
                is_direct
                or "usage" in attempt
                or "input" in attempt
                or "input_tokens" in attempt
                or "output_tokens" in attempt
                or "model" in attempt
                or "session_uuid" in attempt
            ):
                emit(attempt, attempt_idx, 0, attempt)
    return rows


def parse_hd(arg: Any = None, **kwargs: Any) -> dict[str, Any]:
    root, cfg = _resolve(arg, kwargs, "hd_cache", _default_hd_cache)
    host, include, exclude, since_raw, lookback_raw = _resolve_filters(kwargs, cfg)
    since = coerce_since(lookback_raw if lookback_raw is not None else since_raw)
    result = _result()
    result["hd_session_ids"] = []
    root_missing = root is None or not root.exists()
    root_symlink = root is not None and root.is_symlink()
    journal_path: Path | None = None
    if "journal_path" in kwargs:
        journal_path = Path(kwargs["journal_path"])
    elif root is not None and not root_symlink:
        journal_path = root / "journal.jsonl"
        if root.is_file():
            journal_path = root
    found_any = False

    if journal_path is not None and journal_path.is_file() and not journal_path.is_symlink():
        found_any = True
        occurrences: dict[str, int] = {}
        records_with_lines: list[tuple[str, dict[str, Any]]] = []
        _bump(result, "files_read")
        try:
            journal_text = journal_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            journal_text = ""
            _bump(result, "corrupt_lines")
        for line in journal_text.split("\n"):
            if not line.strip():
                continue
            try:
                parsed: Any = json.loads(line)
            except ValueError:
                _bump(result, "corrupt_lines")
                continue
            if not isinstance(parsed, dict):
                _bump(result, "corrupt_lines")
                continue
            records_with_lines.append((line.strip(), {str(k): v for k, v in parsed.items()}))
        for raw_line, record in records_with_lines:
            canonical = _canonical(record)
            occurrence = occurrences.get(raw_line, 0)
            occurrences[raw_line] = occurrence + 1
            event_id = _first_str(record, ("event_id", "eventId"))
            if not event_id:
                event_id = _hash_id(canonical, occurrence)
            repo_values = _repo_candidates_from(record)
            if not _repo_allowed_values(repo_values, include, exclude):
                _bump(result, "filtered_records")
                continue
            ts_text = format_ts(_first_present(record, ("ts", "timestamp", "time")))
            if not _since_ok(ts_text, since):
                continue
            text_value = ""
            if isinstance(record.get("text"), str):
                text_value = record["text"]
            elif isinstance(record.get("note"), Mapping):
                text_value = _text_from_content(record.get("note"))
            elif isinstance(record.get("note"), str):
                text_value = record["note"]
            elif isinstance(record.get("friction"), str):
                text_value = record["friction"]
            elif isinstance(record.get("friction"), Mapping):
                text_value = _text_from_content(record.get("friction"))
            raw_with_id = dict(record)
            raw_with_id["event_id"] = event_id
            result["hd_events"].append(
                {
                    "host": host,
                    "event_id": event_id,
                    "event": _first_str(record, ("event", "type")),
                    "ts": ts_text,
                    "lead_session": _first_str(record, ("lead_session", "leadSession")),
                    "repo_key": repo_values[0] if repo_values else "",
                    "repo_root": _first_str(record, ("repo_root", "repoRoot", "root", "project")),
                    "branch": _first_str(record, ("branch",)),
                    "name": _first_str(record, ("name",)),
                    "role": _first_str(record, ("role",)),
                    "harness": _first_str(record, ("harness", "agent")),
                    "slot": _first_str(record, ("slot",)),
                    "model": _model_of(record),
                    "thinking": _first_str(record, ("thinking", "thinkingLevel")),
                    "review_id": _first_str(record, ("review_id", "reviewId")),
                    "ask_id": _first_str(record, ("ask_id", "askId")),
                    "status": _first_str(record, ("status", "state")),
                    "final_outcome": _first_str(record, ("final_outcome", "outcome")),
                    "kind": _first_str(record, ("kind",)),
                    "text": text_value,
                    "raw": raw_with_id,
                }
            )
            if (
                _as_str(record.get("event")) == "ask"
                or "attempts" in record
                or "usage_entries" in record
            ):
                for usage_row in _usage_rows_from_attempts(
                    record, host=host, repo_values=repo_values, event_id=event_id
                ):
                    if _since_ok(usage_row.get("ts"), since):
                        result["usage_entries"].append(usage_row)

    reviews_path: Path | None = (
        Path(kwargs["reviews_path"])
        if "reviews_path" in kwargs
        else (root / "reviews.jsonl" if root is not None and not root.is_symlink() else None)
    )
    if reviews_path is not None and reviews_path.is_file() and not reviews_path.is_symlink():
        found_any = True
        occurrences_r: dict[str, int] = {}
        _bump(result, "files_read")
        try:
            reviews_text = reviews_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            reviews_text = ""
            _bump(result, "corrupt_lines")
        for line in reviews_text.split("\n"):
            if not line.strip():
                continue
            try:
                parsed_r: Any = json.loads(line)
            except ValueError:
                _bump(result, "corrupt_lines")
                continue
            if not isinstance(parsed_r, dict):
                _bump(result, "corrupt_lines")
                continue
            record_r = {str(k): v for k, v in parsed_r.items()}
            occurrence_r = occurrences_r.get(line.strip(), 0)
            occurrences_r[line.strip()] = occurrence_r + 1
            review_id = _first_str(record_r, ("id", "review_id", "reviewId"))
            review_key = _first_str(record_r, ("review_key", "reviewKey")) or review_id
            if not review_key:
                review_key = _hash_id(_canonical(record_r), occurrence_r)
            repo_values_r = _repo_candidates_from(record_r)
            root_value = _first_str(record_r, ("root", "repo_root", "project", "cwd"))
            if root_value and root_value not in repo_values_r:
                repo_values_r.insert(0, root_value)
            if not _repo_allowed_values(repo_values_r, include, exclude):
                _bump(result, "filtered_records")
                continue
            ts_value_r = record_r.get("ts") or record_r.get("timestamp")
            result["hd_reviews"].append(
                {
                    "host": host,
                    "review_key": review_key,
                    "review_id": review_id,
                    "repo_key": repo_values_r[0] if repo_values_r else "",
                    "branch": _first_str(record_r, ("branch",)),
                    "head": _first_str(record_r, ("head",)),
                    "model": _model_of(record_r),
                    "name": _first_str(record_r, ("name",)),
                    "target": _first_str(record_r, ("target",)),
                    "ts": format_ts(ts_value_r) if ts_value_r is not None else None,
                    "raw": record_r,
                }
            )

    retro_paths_value: Any = kwargs.get("retro_log") or kwargs.get("retro_log_paths")
    retro_paths: list[Path] = []
    if retro_paths_value is not None:
        if isinstance(retro_paths_value, (list, tuple)):
            retro_paths = [Path(str(p)) for p in retro_paths_value]
        else:
            retro_paths = [Path(str(retro_paths_value))]
    else:
        cfg_paths = cfg.get("paths") if isinstance(cfg.get("paths"), Mapping) else {}
        cfg_retro = cfg_paths.get("retro_log") if isinstance(cfg_paths, Mapping) else None
        if cfg_retro is None:
            cfg_retro = cfg.get("retro_log")
        if cfg_retro is not None:
            if isinstance(cfg_retro, (list, tuple)):
                retro_paths = [Path(str(p)) for p in cfg_retro]
            else:
                retro_paths = [Path(str(cfg_retro))]
        else:
            retro_paths = _default_retro_log_paths()
    seen_retro: set[str] = set()
    unique_retro: list[Path] = []
    for retro_path in retro_paths:
        key = os.path.abspath(str(retro_path))
        if key not in seen_retro:
            seen_retro.add(key)
            unique_retro.append(retro_path)
    for retro_path in unique_retro:
        if not retro_path.is_file():
            continue
        found_any = True
        occurrences_l: dict[str, int] = {}
        _bump(result, "files_read")
        try:
            retro_text = retro_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            _bump(result, "corrupt_lines")
            continue
        for line in retro_text.split("\n"):
            if not line.strip():
                continue
            try:
                parsed_l: Any = json.loads(line)
            except ValueError:
                _bump(result, "corrupt_lines")
                continue
            if not isinstance(parsed_l, dict):
                _bump(result, "corrupt_lines")
                continue
            record_l = {str(k): v for k, v in parsed_l.items()}
            occurrence_l = occurrences_l.get(line.strip(), 0)
            occurrences_l[line.strip()] = occurrence_l + 1
            repo_values_l = _repo_candidates_from(record_l)
            if not _repo_allowed_values(repo_values_l, include, exclude):
                _bump(result, "filtered_records")
                continue
            ts_l = _first_present(record_l, ("ts", "date", "timestamp", "time"))
            ts_text_l = format_ts(ts_l) if ts_l is not None else ""
            date_value = _as_str(record_l.get("date")) or ts_text_l
            entry_key = _first_str(record_l, ("entry_key", "entryKey", "id"))
            if not entry_key:
                entry_key = _hash_id(_canonical(record_l), occurrence_l)
            if lookback_raw is not None:
                lookback_dt = coerce_since(lookback_raw)
                if lookback_dt is not None and not _since_ok(ts_text_l, lookback_dt):
                    continue
            result["retro_log_entries"].append(
                {
                    "host": host,
                    "entry_key": entry_key,
                    "repo_key": repo_values_l[0] if repo_values_l else "",
                    "ts": ts_text_l,
                    "date": date_value,
                    "models": record_l.get("models")
                    if isinstance(record_l.get("models"), list)
                    else [],
                    "applied": record_l.get("applied")
                    if isinstance(record_l.get("applied"), list)
                    else [],
                    "rejected": record_l.get("rejected")
                    if isinstance(record_l.get("rejected"), list)
                    else [],
                    "open": record_l.get("open") if isinstance(record_l.get("open"), list) else [],
                    "raw": record_l,
                }
            )

    sessions_root = (
        root / "sessions" if root is not None and not root_symlink and root.is_dir() else None
    )
    pi_session_files: list[Path] = []
    search_roots: list[Path] = []
    if sessions_root is not None and sessions_root.is_dir() and not sessions_root.is_symlink():
        search_roots.append(sessions_root)
    direct_pi = (
        root / "pi-sessions" if root is not None and not root_symlink and root.is_dir() else None
    )
    if direct_pi is not None and direct_pi.is_dir():
        search_roots.append(direct_pi)
    for search_root in search_roots:
        walked, skipped_walk = _walk_jsonl(search_root)
        result["counters"]["skipped_symlinks"] += skipped_walk
        for candidate in walked:
            if "pi-sessions" in candidate.parts or search_root == direct_pi:
                pi_session_files.append(candidate)
    hd_session_ids: set[str] = set()
    for pi_file in sorted(set(pi_session_files)):
        found_any = True
        header_id = _session_id_from_pi_header(pi_file)
        if header_id:
            hd_session_ids.add(header_id)
        _parse_pi_file(
            pi_file,
            host=host,
            include_repos=include,
            exclude_repos=exclude,
            since=since,
            source_override="hd_pi_session",
            forced_role="hd_worker",
            result=result,
        )
    result["hd_session_ids"] = sorted(hd_session_ids)

    if not found_any:
        result["status"] = "missing"
        result["error"] = "hd cache missing" if root_missing else "hd artifacts missing"
    return result


def _read_sqlite_snapshot(db_path: Path, reader: Callable[[sqlite3.Connection], _T]) -> _T:
    last_error: Exception | None = None
    for _attempt in range(2):
        tmpdir = tempfile.TemporaryDirectory()
        try:
            tmp_root = Path(tmpdir.name)
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(db_path) + suffix)
                if src.is_file():
                    shutil.copy2(src, tmp_root / src.name)
            copied = tmp_root / db_path.name
            if not copied.is_file():
                raise FileNotFoundError("sqlite db missing")
            uri = f"file:{quote(str(copied))}?mode=ro"
            conn = sqlite3.connect(uri, uri=True)
            try:
                conn.row_factory = sqlite3.Row
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("PRAGMA query_only=ON")
                return reader(conn)
            finally:
                conn.close()
        except (sqlite3.Error, OSError, ValueError) as error:
            last_error = error
            continue
        finally:
            tmpdir.cleanup()
    if last_error is not None:
        raise last_error
    raise sqlite3.DatabaseError("sqlite snapshot unreadable")


def _table_rows(conn: sqlite3.Connection, candidates: Iterable[str]) -> list[dict[str, Any]]:
    existing = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    for name in candidates:
        if name in existing:
            rows = conn.execute(f"SELECT * FROM {name}").fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                result.append(dict(zip((str(k) for k in row.keys()), row)))  # noqa: SIM118
            return result
    return []


def _clean_agy_text(text: str) -> str:
    cleaned = text
    for pattern in _STRIP_TAGS:
        cleaned = pattern.sub("", cleaned)
    return cleaned.strip()


def _agy_db_info(db_path: Path) -> tuple[dict[str, dict[str, Any]], str]:
    candidates = ("conversation_summaries", "conversations", "summaries", "conversation_summary")

    def reader(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        existing = {
            str(row[0])
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if not any(name in existing for name in candidates):
            raise sqlite3.DatabaseError("conversation_summaries table missing")
        rows = _table_rows(conn, candidates)
        info: dict[str, dict[str, Any]] = {}
        for row in rows:
            cid = _first_str(row, ("conversation_id", "id", "cid", "conversationId"))
            if cid:
                info[cid] = row
        return info

    try:
        return _read_sqlite_snapshot(db_path, reader), ""
    except Exception as error:  # noqa: BLE001 - corrupt snapshot maps to missing
        return {}, schema.redact_text(str(error))


def parse_agy(arg: Any = None, **kwargs: Any) -> dict[str, Any]:
    root, cfg = _resolve(arg, kwargs, "agy_dir", _default_agy_dir)
    host, include, exclude, since_raw, lookback_raw = _resolve_filters(kwargs, cfg)
    since = coerce_since(lookback_raw if lookback_raw is not None else since_raw)
    result = _result()
    if root is None:
        result["status"] = "missing"
        result["error"] = "agy dir missing"
        return result
    agy_dir = root
    agy_root_symlink = agy_dir.is_symlink() and not agy_dir.is_file()
    db_path = agy_dir if agy_dir.is_file() else agy_dir / "conversation_summaries.db"
    if agy_dir.is_file():
        agy_dir = agy_dir.parent
        agy_root_symlink = False
    if not db_path.is_file() and not agy_root_symlink:
        walked_db: list[Path] = []
        if agy_dir.is_dir() and not agy_dir.is_symlink():
            for dirpath, dirnames, filenames in os.walk(agy_dir, followlinks=False):
                dirnames[:] = [d for d in dirnames if not (Path(dirpath) / d).is_symlink()]
                for filename in filenames:
                    if filename == "conversation_summaries.db":
                        full = Path(dirpath) / filename
                        if not full.is_symlink():
                            walked_db.append(full)
        if walked_db:
            db_path = sorted(walked_db)[0]
            agy_dir = db_path.parent
    db_info: dict[str, dict[str, Any]] = {}
    db_error = ""
    db_missing = agy_root_symlink or not db_path.is_file()
    if not db_missing:
        db_info, db_error = _agy_db_info(db_path)
    transcript_files: list[Path] = []
    brain_dir = agy_dir / "brain"
    search_root: Path | None = brain_dir if brain_dir.is_dir() else agy_dir
    if (
        not agy_root_symlink
        and search_root is not None
        and search_root.is_dir()
        and not search_root.is_symlink()
    ):
        walked, skipped = _walk_jsonl(search_root)
        result["counters"]["skipped_symlinks"] += skipped
        for candidate in walked:
            if candidate.name == "transcript_full.jsonl" and "chunks" not in candidate.parts:
                transcript_files.append(candidate)
    sessions: dict[str, dict[str, Any]] = {}

    def ensure_session(
        cid: str, repo_values: list[str], depth: Any, started_hint: str = ""
    ) -> dict[str, Any]:
        if cid in sessions:
            entry = sessions[cid]
            if repo_values and not entry.get("_repo_values"):
                entry["_repo_values"] = repo_values
            return entry
        if depth is None or depth == "":
            depth_value: Any = 0
        else:
            depth_value = depth
        try:
            depth_num = int(depth_value)
        except (TypeError, ValueError):
            depth_num = 0
        entry_new: dict[str, Any] = {
            "cid": cid,
            "role": "lead" if depth_num == 0 else "nested",
            "repo_values": repo_values,
            "_repo_values": repo_values,
            "started": started_hint,
            "ended": "",
            "turns": [],
            "usages": [],
            "compactions": 0,
            "tool_calls": 0,
            "human_turns": 0,
        }
        sessions[cid] = entry_new
        return entry_new

    for cid, row in db_info.items():
        workspace_raw = (
            row.get("workspace_uris") or row.get("workspace") or row.get("workspace_uri") or ""
        )
        repo_values_db: list[str] = []
        if isinstance(workspace_raw, str) and workspace_raw:
            try:
                parsed_ws: Any = json.loads(workspace_raw)
            except ValueError:
                parsed_ws = workspace_raw
            if isinstance(parsed_ws, list):
                for item in parsed_ws:
                    if isinstance(item, str):
                        text = item
                        if text.startswith("file://"):
                            text = text[len("file://") :]
                        repo_values_db.append(text)
            elif isinstance(parsed_ws, str):
                repo_values_db.append(parsed_ws)
        project_value = _first_str(row, ("project", "project_id", "cwd", "directory"))
        if project_value:
            repo_values_db.append(project_value)
        started_hint = format_ts(
            _first_present(
                row, ("last_modified_time", "last_user_input_time", "created_at", "timestamp")
            )
        )
        ensure_session(
            cid, repo_values_db, _first_present(row, ("nesting_depth", "depth")), started_hint
        )

    for transcript in transcript_files:
        if (db_error or db_missing) and (include or exclude):
            continue
        cid_from_path = ""
        parts = transcript.parts
        if "brain" in parts:
            brain_index = len(parts) - 1 - parts[::-1].index("brain")
            if brain_index + 1 < len(parts):
                cid_from_path = parts[brain_index + 1]
        if not cid_from_path:
            cid_from_path = transcript.parent.name
        db_row = db_info.get(cid_from_path, {})
        repo_values_t = _repo_candidates_from(db_row) if db_row else []
        if not repo_values_t and cid_from_path in sessions:
            existing_vals = sessions[cid_from_path].get("_repo_values")
            if isinstance(existing_vals, list):
                repo_values_t = [str(x) for x in existing_vals]
        if (include or exclude) and not repo_values_t:
            continue
        depth_t = _first_present(db_row, ("nesting_depth", "depth")) if db_row else 0
        entry_t = ensure_session(cid_from_path, repo_values_t, depth_t)
        records_t = _read_jsonl(transcript, result)
        for index_t, record_t in enumerate(records_t):
            ts_t = format_ts(_first_present(record_t, ("created_at", "timestamp", "ts", "time")))
            if ts_t:
                if not entry_t.get("started"):
                    entry_t["started"] = ts_t
                entry_t["ended"] = ts_t
            source_t = _as_str(record_t.get("source"))
            type_t = _as_str(record_t.get("type"))
            step_value = record_t.get("step_index")
            step_text = (
                str(step_value)
                if step_value is not None
                else _first_str(record_t, ("id", "entry_id")) or f"step-{index_t}"
            )
            content_t = record_t.get("content")
            text_t = _text_from_content(content_t) if not isinstance(content_t, str) else content_t
            if source_t == "USER_EXPLICIT" or type_t == "USER_INPUT":
                cleaned = _clean_agy_text(text_t)
                entry_t["turns"].append(
                    {
                        "turn_id": step_text,
                        "ts": ts_t,
                        "role": "user",
                        "excerpt": cleaned,
                        "is_gate_feedback": 0,
                    }
                )
                entry_t["human_turns"] = int(entry_t.get("human_turns") or 0) + 1
            elif type_t == "PLANNER_RESPONSE" or source_t == "PLANNER_RESPONSE":
                toks_t = _tokens(record_t)
                model_t = _model_of(record_t)
                entry_t["usages"].append(
                    {
                        "host": host,
                        "session_id": cid_from_path,
                        "entry_id": step_text,
                        "source": "agy",
                        "harness": "agy",
                        "role": entry_t.get("role", "lead"),
                        "ts": ts_t,
                        "model": model_t,
                        "input_tokens": toks_t["input_tokens"],
                        "output_tokens": toks_t["output_tokens"],
                        "cache_read_tokens": toks_t["cache_read_tokens"],
                        "cache_write_tokens": toks_t["cache_write_tokens"],
                        "cost_usd": None,
                        "priced": 0,
                        "raw": {"step_index": step_text, "type": type_t},
                    }
                )
            elif type_t == "CHECKPOINT" or source_t == "CHECKPOINT" or "CHECKPOINT" in type_t:
                entry_t["compactions"] = int(entry_t.get("compactions") or 0) + 1
            if "TOOL" in type_t.upper() or "TOOL" in source_t.upper():
                entry_t["tool_calls"] = int(entry_t.get("tool_calls") or 0) + 1

    found_transcript = bool(transcript_files)
    for cid, entry_s in sessions.items():
        repo_vals = entry_s.get("_repo_values")
        repo_list = [str(x) for x in repo_vals] if isinstance(repo_vals, list) else []
        if not _repo_allowed_values(repo_list, include, exclude):
            _bump(result, "filtered_records")
            continue
        repo_key_s = repo_list[0] if repo_list else ""
        turns_s = [t for t in entry_s.get("turns", []) if _since_ok(t.get("ts"), since)]
        usages_s = [u for u in entry_s.get("usages", []) if _since_ok(u.get("ts"), since)]
        if (
            since is not None
            and not turns_s
            and not usages_s
            and parse_ts(entry_s.get("started")) is not None
            and not _since_ok(entry_s.get("started"), since)
        ):
            continue
        human_s = sum(1 for t in turns_s if not t.get("is_gate_feedback"))
        models_s: list[str] = []
        for usage_s in usages_s:
            model_s = _as_str(usage_s.get("model"))
            if model_s and model_s not in models_s:
                models_s.append(model_s)
        result["lead_sessions"].append(
            {
                "host": host,
                "harness": "agy",
                "session_id": cid,
                "role": entry_s.get("role", "lead"),
                "repo_key": repo_key_s,
                "project": repo_key_s,
                "cwd": repo_key_s,
                "started_at": entry_s.get("started", ""),
                "ended_at": entry_s.get("ended", ""),
                "models": models_s,
                "tokens": {},
                "cost_usd": None,
                "compactions": int(entry_s.get("compactions") or 0),
                "human_turns": human_s,
                "tool_calls": int(entry_s.get("tool_calls") or 0),
                "raw": {"id": cid, "role": entry_s.get("role", "lead")},
            }
        )
        for turn_s in turns_s:
            result["lead_turns"].append(
                {
                    "host": host,
                    "harness": "agy",
                    "session_id": cid,
                    "turn_id": turn_s.get("turn_id", ""),
                    "ts": turn_s.get("ts", ""),
                    "role": turn_s.get("role", "user"),
                    "repo_key": repo_key_s,
                    "excerpt": turn_s.get("excerpt", ""),
                    "is_gate_feedback": turn_s.get("is_gate_feedback", 0),
                }
            )
        for usage_s in usages_s:
            usage_s["repo_key"] = repo_key_s
        result["usage_entries"].extend(usages_s)

    if db_error:
        result["status"] = "missing"
        result["error"] = schema.bound_excerpt(db_error)
    elif db_missing and not found_transcript and not db_info:
        result["status"] = "missing"
        result["error"] = "agy db missing"
    elif db_missing and not db_info and not found_transcript:
        result["status"] = "missing"
    return result


def _parse_codex_file(
    path: Path,
    *,
    host: str,
    include_repos: list[str],
    exclude_repos: list[str],
    since: datetime | None,
    result: dict[str, Any],
) -> None:
    records = _read_jsonl(path, result)
    session_id = ""
    cwd = ""
    repo_values: list[str] = []
    started = ""
    ended = ""
    current_model = ""
    assistant_count = 0
    assistant_texts: set[str] = set()
    tool_calls = 0
    all_turns: list[dict[str, Any]] = []
    seen_turn_keys: set[tuple[str, str]] = set()
    token_usages: list[dict[str, Any]] = []
    assistant_messages: list[dict[str, Any]] = []

    def add_turn(entry_id: str, ts_text: str, text: str) -> None:
        if text.startswith("# AGENTS.md instructions") or text.startswith("<INSTRUCTIONS>"):
            return
        key = (ts_text, text[:200])
        if key in seen_turn_keys:
            return
        seen_turn_keys.add(key)
        all_turns.append(
            {
                "turn_id": entry_id,
                "ts": ts_text,
                "role": "user",
                "excerpt": text,
                "is_gate_feedback": 0,
            }
        )

    for index, record in enumerate(records):
        payload_raw = record.get("payload")
        payload: Mapping[str, Any] = payload_raw if isinstance(payload_raw, Mapping) else record
        ptype = _as_str(payload.get("type") or record.get("type"))
        ts_text = format_ts(
            _first_present(record, ("timestamp", "ts", "time"))
            or _first_present(payload, ("timestamp", "ts", "time"))
        )
        if ts_text:
            if not started:
                started = ts_text
            ended = ts_text
        ordinal = record.get("ordinal")
        entry_id = _first_str(payload, ("id", "entry_id"))
        if not entry_id:
            entry_id = _first_str(record, ("id", "entry_id"))
        if not entry_id:
            entry_id = str(ordinal) if isinstance(ordinal, (int, float)) else f"entry-{index}"
        if ptype == "session_meta":
            session_id = session_id or _first_str(payload, ("session_id", "id"))
            cwd = cwd or _first_str(payload, ("cwd", "directory"))
            repo_values = _repo_candidates_from(payload) or repo_values
            continue
        if ptype == "turn_context":
            current_model = _model_of(payload) or current_model
            if not cwd:
                cwd = _first_str(payload, ("cwd", "directory"))
            continue
        if not session_id:
            session_id = _first_str(payload, ("session_id", "sessionId")) or _first_str(
                record, ("session_id",)
            )
        if not cwd:
            cwd = _first_str(payload, ("cwd", "directory")) or _first_str(record, ("cwd",))
        if ptype == "token_count":
            info = payload.get("info") if isinstance(payload.get("info"), Mapping) else {}
            last_usage = info.get("last_token_usage") if isinstance(info, Mapping) else None
            usage_source: Mapping[str, Any] = (
                last_usage if isinstance(last_usage, Mapping) else payload
            )
            toks = _tokens(usage_source)
            if not any(toks.values()) and isinstance(info, Mapping):
                toks = _tokens(info)
            token_usages.append(
                {
                    "entry_id": entry_id,
                    "ts": ts_text,
                    "model": current_model or _model_of(payload),
                    "tokens": toks,
                }
            )
            continue
        if ptype in ("function_call", "custom_tool_call", "local_shell_call", "tool_call"):
            tool_calls += 1
            continue
        role_value = _as_str(payload.get("role"))
        if ptype == "message":
            text = _text_from_content(payload.get("content")) or _text_from_content(
                payload.get("text")
            )
            if role_value == "user":
                add_turn(entry_id, ts_text, text)
            elif role_value == "assistant":
                if text not in assistant_texts:
                    assistant_texts.add(text)
                    assistant_count += 1
                tool_calls += _tool_call_count(payload.get("content"), payload)
                assistant_messages.append(
                    {
                        "entry_id": entry_id,
                        "ts": ts_text,
                        "model": _model_of(payload) or current_model,
                        "payload": payload,
                        "record": record,
                    }
                )
            continue
        if ptype == "user_message":
            text = (
                _as_str(payload.get("message"))
                or _text_from_content(payload.get("content"))
                or _as_str(payload.get("text"))
            )
            add_turn(entry_id, ts_text, text)
            continue
        if ptype == "agent_message":
            text = (
                _as_str(payload.get("message"))
                or _text_from_content(payload.get("content"))
                or _as_str(payload.get("text"))
            )
            if text not in assistant_texts:
                assistant_texts.add(text)
                assistant_count += 1
            assistant_messages.append(
                {
                    "entry_id": entry_id,
                    "ts": ts_text,
                    "model": _model_of(payload) or current_model,
                    "payload": payload,
                    "record": record,
                }
            )
            continue
        if role_value in ("user", "assistant") and ptype in ("", "message", "response_item"):
            text = _text_from_content(payload.get("content")) or _text_from_content(
                payload.get("text")
            )
            if role_value == "user":
                add_turn(entry_id, ts_text, text)
            else:
                if text not in assistant_texts:
                    assistant_texts.add(text)
                    assistant_count += 1
                assistant_messages.append(
                    {
                        "entry_id": entry_id,
                        "ts": ts_text,
                        "model": _model_of(payload) or current_model,
                        "payload": payload,
                        "record": record,
                    }
                )

    if not session_id:
        match = _UUID_IN_NAME.search(path.stem)
        session_id = match.group(0) if match else path.stem
    if not repo_values and cwd:
        repo_values = [cwd]
    if not _repo_allowed_values(repo_values, include_repos, exclude_repos):
        _bump(result, "filtered_records")
        return
    repo_key = repo_values[0] if repo_values else ""
    role = "smoke" if assistant_count == 0 else "lead"
    usages: list[dict[str, Any]] = []
    if token_usages:
        for item in token_usages:
            toks_i: dict[str, int] = item.get("tokens") or {}
            usages.append(
                {
                    "host": host,
                    "session_id": session_id,
                    "entry_id": item.get("entry_id", ""),
                    "source": "codex",
                    "harness": "codex",
                    "role": role,
                    "repo_key": repo_key,
                    "ts": item.get("ts", ""),
                    "model": item.get("model", ""),
                    "input_tokens": int(toks_i.get("input_tokens") or 0),
                    "output_tokens": int(toks_i.get("output_tokens") or 0),
                    "cache_read_tokens": int(toks_i.get("cache_read_tokens") or 0),
                    "cache_write_tokens": int(toks_i.get("cache_write_tokens") or 0),
                    "cost_usd": None,
                    "priced": 0,
                }
            )
    else:
        for item_a in assistant_messages:
            payload_a: Mapping[str, Any] = item_a.get("payload") or {}
            record_a: Mapping[str, Any] = item_a.get("record") or {}
            merged_a: dict[str, Any] = {str(k): v for k, v in record_a.items()}
            merged_a.update({str(k): v for k, v in payload_a.items()})
            toks_a = _tokens(merged_a)
            usages.append(
                {
                    "host": host,
                    "session_id": session_id,
                    "entry_id": item_a.get("entry_id", ""),
                    "source": "codex",
                    "harness": "codex",
                    "role": role,
                    "repo_key": repo_key,
                    "ts": item_a.get("ts", ""),
                    "model": item_a.get("model", ""),
                    "input_tokens": toks_a["input_tokens"],
                    "output_tokens": toks_a["output_tokens"],
                    "cache_read_tokens": toks_a["cache_read_tokens"],
                    "cache_write_tokens": toks_a["cache_write_tokens"],
                    "cost_usd": _cost(merged_a),
                    "priced": 1 if _cost(merged_a) is not None else 0,
                }
            )
    turns = [t for t in all_turns if _since_ok(t.get("ts"), since)]
    kept_usages = [u for u in usages if _since_ok(u.get("ts"), since)]
    if (
        since is not None
        and not turns
        and not kept_usages
        and parse_ts(started) is not None
        and not _since_ok(started, since)
    ):
        return
    models: list[str] = []
    for usage_m in kept_usages:
        model_m = _as_str(usage_m.get("model"))
        if model_m and model_m not in models:
            models.append(model_m)
    aggregate: dict[str, int] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    for usage_m in kept_usages:
        for key_a in aggregate:
            aggregate[key_a] += int(usage_m.get(key_a) or 0)
    result["lead_sessions"].append(
        {
            "host": host,
            "harness": "codex",
            "session_id": session_id,
            "role": role,
            "repo_key": repo_key,
            "project": cwd,
            "cwd": cwd,
            "started_at": started,
            "ended_at": ended,
            "models": models,
            "tokens": aggregate,
            "cost_usd": None,
            "compactions": 0,
            "human_turns": len(turns),
            "tool_calls": tool_calls,
            "raw": {"id": session_id, "cwd": cwd, "role": role},
        }
    )
    for turn_c in turns:
        result["lead_turns"].append(
            {
                "host": host,
                "harness": "codex",
                "session_id": session_id,
                "turn_id": turn_c.get("turn_id", ""),
                "ts": turn_c.get("ts", ""),
                "role": "user",
                "repo_key": repo_key,
                "excerpt": turn_c.get("excerpt", ""),
                "is_gate_feedback": 0,
            }
        )
    result["usage_entries"].extend(kept_usages)


def parse_codex(arg: Any = None, **kwargs: Any) -> dict[str, Any]:
    root, cfg = _resolve(arg, kwargs, "codex_dir", _default_codex_dir)
    host, include, exclude, since_raw, lookback_raw = _resolve_filters(kwargs, cfg)
    since = coerce_since(lookback_raw if lookback_raw is not None else since_raw)
    result = _result()
    if root is None or not root.exists():
        result["status"] = "missing"
        result["error"] = "codex sessions missing"
        return result
    files, skipped = _walk_jsonl(root)
    result["counters"]["skipped_symlinks"] += skipped
    rollout_files = [f for f in files if f.name.startswith("rollout-")]
    for path in rollout_files:
        _parse_codex_file(
            path,
            host=host,
            include_repos=include,
            exclude_repos=exclude,
            since=since,
            result=result,
        )
    return result


def _parse_json_maybe(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return {str(k): v for k, v in value.items()}
    if isinstance(value, str) and value.strip():
        try:
            parsed: Any = json.loads(value)
        except ValueError:
            return {}
        if isinstance(parsed, dict):
            return {str(k): v for k, v in parsed.items()}
    return {}


def parse_opencode(arg: Any = None, **kwargs: Any) -> dict[str, Any]:
    root, cfg = _resolve(arg, kwargs, "opencode_db", _default_opencode_db)
    host, include, exclude, since_raw, lookback_raw = _resolve_filters(kwargs, cfg)
    since = coerce_since(lookback_raw if lookback_raw is not None else since_raw)
    result = _result()
    if root is None:
        result["status"] = "missing"
        result["error"] = "opencode db missing"
        return result
    db_path = root
    if db_path.is_dir():
        candidate = db_path / "opencode.db"
        db_path = candidate
    if not db_path.is_file():
        result["status"] = "missing"
        result["error"] = "opencode db missing"
        return result

    def reader(conn: sqlite3.Connection) -> dict[str, Any]:
        sessions = _table_rows(conn, ("session", "sessions"))
        if not sessions:
            names = {
                str(row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "session" not in names and "sessions" not in names:
                raise sqlite3.DatabaseError("session table missing")
        messages = _table_rows(conn, ("message", "messages", "session_message"))
        parts = _table_rows(conn, ("part", "parts", "session_part"))
        return {"sessions": sessions, "messages": messages, "parts": parts}

    try:
        data = _read_sqlite_snapshot(db_path, reader)
    except Exception as error:  # noqa: BLE001 - corrupt snapshot maps to missing
        result["status"] = "missing"
        result["error"] = schema.bound_excerpt(schema.redact_text(str(error)))
        return result

    parts_by_message: dict[str, list[dict[str, Any]]] = {}
    for part_row in data.get("parts", []):
        message_key = _first_str(part_row, ("message_id", "messageId", "message"))
        if message_key:
            parts_by_message.setdefault(message_key, []).append(part_row)
    messages_by_session: dict[str, list[dict[str, Any]]] = {}
    for message_row in data.get("messages", []):
        session_key = _first_str(message_row, ("session_id", "sessionId", "session"))
        messages_by_session.setdefault(session_key, []).append(message_row)

    for session_row in data.get("sessions", []):
        session_id = _first_str(session_row, ("id", "session_id", "sessionId"))
        if not session_id:
            continue
        directory = _first_str(session_row, ("directory", "cwd", "path_dir", "worktree"))
        repo_values_o: list[str] = []
        for cand_key in ("directory", "cwd", "worktree", "path"):
            cand_val = session_row.get(cand_key)
            if isinstance(cand_val, str) and cand_val:
                repo_values_o.append(cand_val)
        project_id = _first_str(session_row, ("project_id", "project"))
        if project_id and project_id != "global" and "/" in project_id:
            repo_values_o.append(project_id)
        if not _repo_allowed_values(repo_values_o, include, exclude):
            _bump(result, "filtered_records")
            continue
        repo_key_o = repo_values_o[0] if repo_values_o else ""
        rows_o = list(messages_by_session.get(session_id, []))
        rows_o.sort(
            key=lambda r: (
                _as_str(r.get("time_created") or r.get("created_at") or r.get("timestamp")),
                _as_str(r.get("id")),
            )
        )
        assistant_count_o = 0
        tool_calls_o = 0
        turns_o: list[dict[str, Any]] = []
        usages_o: list[dict[str, Any]] = []
        models_o: list[str] = []
        total_cost_o: float | None = None
        aggregate_o: dict[str, int] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
        }
        for message_row in rows_o:
            message_id = _first_str(message_row, ("id", "message_id"))
            raw_data = message_row.get("data")
            data_dict = _parse_json_maybe(raw_data)
            if not data_dict:
                data_dict = {str(k): v for k, v in message_row.items()}
            role_o = _as_str(
                data_dict.get("role") or message_row.get("role") or message_row.get("type")
            )
            ts_o = format_ts(
                _first_present(message_row, ("time_created", "created_at", "timestamp", "ts"))
                or _first_present(data_dict, ("created_at", "timestamp"))
            )
            part_rows = parts_by_message.get(message_id, [])
            text_parts: list[str] = []
            for part_row in part_rows:
                part_data = _parse_json_maybe(part_row.get("data")) or {
                    str(k): v for k, v in part_row.items()
                }
                part_type = _as_str(part_data.get("type") or part_row.get("type"))
                if part_type in ("tool", "tool_call", "toolCall") or "tool" in part_data:
                    tool_calls_o += 1
                if part_type in ("text", ""):
                    part_text = _text_from_content(part_data.get("text")) or _as_str(
                        part_row.get("text")
                    )
                    if not part_text and isinstance(part_data.get("text"), str):
                        part_text = part_data["text"]
                    if part_text:
                        text_parts.append(part_text)
            joined_text = "".join(text_parts)
            if not joined_text:
                joined_text = _text_from_content(data_dict.get("content")) or _as_str(
                    data_dict.get("text")
                )
                if not joined_text and isinstance(message_row.get("content"), str):
                    joined_text = message_row["content"]
            if role_o == "user":
                turns_o.append(
                    {
                        "turn_id": message_id,
                        "ts": ts_o,
                        "role": "user",
                        "excerpt": joined_text,
                        "is_gate_feedback": 1
                        if "hd checked your turn" in joined_text.lower()
                        else 0,
                    }
                )
            elif role_o == "assistant":
                assistant_count_o += 1
                tool_calls_o += _tool_call_count(data_dict.get("content"), data_dict)
                model_o = _model_of(data_dict) or _first_str(data_dict, ("modelID", "modelId"))
                if isinstance(data_dict.get("model"), Mapping):
                    model_o = _first_str(data_dict["model"], ("id", "modelID")) or model_o
                if model_o and model_o not in models_o:
                    models_o.append(model_o)
                toks_o = _tokens(data_dict)
                cost_o = _cost(data_dict)
                if cost_o is not None:
                    total_cost_o = (total_cost_o or 0.0) + cost_o
                for key_o in aggregate_o:
                    aggregate_o[key_o] += int(toks_o.get(key_o) or 0)
                usages_o.append(
                    {
                        "host": host,
                        "session_id": session_id,
                        "entry_id": message_id,
                        "source": "opencode",
                        "harness": "opencode",
                        "role": "",
                        "repo_key": repo_key_o,
                        "ts": ts_o,
                        "model": model_o,
                        "input_tokens": toks_o["input_tokens"],
                        "output_tokens": toks_o["output_tokens"],
                        "cache_read_tokens": toks_o["cache_read_tokens"],
                        "cache_write_tokens": toks_o["cache_write_tokens"],
                        "cost_usd": cost_o,
                        "priced": 1 if cost_o is not None else 0,
                    }
                )
        role_o_final = "smoke" if assistant_count_o == 0 else "lead"
        for usage_o in usages_o:
            usage_o["role"] = role_o_final
        kept_turns_o = [t for t in turns_o if _since_ok(t.get("ts"), since)]
        kept_usages_o = [u for u in usages_o if _since_ok(u.get("ts"), since)]
        started_o = format_ts(
            _first_present(session_row, ("time_created", "created_at", "timestamp"))
        )
        ended_o = format_ts(_first_present(session_row, ("time_updated", "updated_at")))
        if (
            since is not None
            and not kept_turns_o
            and not kept_usages_o
            and parse_ts(started_o) is not None
            and not _since_ok(started_o, since)
        ):
            continue
        human_o = sum(1 for t in kept_turns_o if not t.get("is_gate_feedback"))
        result["lead_sessions"].append(
            {
                "host": host,
                "harness": "opencode",
                "session_id": session_id,
                "role": role_o_final,
                "repo_key": repo_key_o,
                "project": directory,
                "cwd": directory,
                "started_at": started_o,
                "ended_at": ended_o,
                "models": models_o,
                "tokens": aggregate_o,
                "cost_usd": total_cost_o,
                "compactions": 0,
                "human_turns": human_o,
                "tool_calls": tool_calls_o,
                "raw": {"id": session_id, "directory": directory, "role": role_o_final},
            }
        )
        for turn_o in kept_turns_o:
            result["lead_turns"].append(
                {
                    "host": host,
                    "harness": "opencode",
                    "session_id": session_id,
                    "turn_id": turn_o.get("turn_id", ""),
                    "ts": turn_o.get("ts", ""),
                    "role": "user",
                    "repo_key": repo_key_o,
                    "excerpt": turn_o.get("excerpt", ""),
                    "is_gate_feedback": turn_o.get("is_gate_feedback", 0),
                }
            )
        result["usage_entries"].extend(kept_usages_o)
    return result
