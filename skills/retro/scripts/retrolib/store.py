from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import schema

TABLE_COLUMNS: dict[str, tuple[str, ...]] = {
    "sources": ("host", "source", "status", "last_synced_at", "cursor", "error"),
    "hd_events": (
        "host",
        "event_id",
        "event",
        "ts",
        "lead_session",
        "repo_key",
        "repo_root",
        "branch",
        "name",
        "role",
        "harness",
        "slot",
        "model",
        "thinking",
        "review_id",
        "ask_id",
        "status",
        "final_outcome",
        "kind",
        "text",
        "raw_json",
    ),
    "hd_reviews": (
        "host",
        "review_key",
        "review_id",
        "repo_key",
        "branch",
        "head",
        "model",
        "name",
        "target",
        "ts",
        "raw_json",
    ),
    "retro_log_entries": (
        "host",
        "entry_key",
        "repo_key",
        "ts",
        "date",
        "models_json",
        "applied_json",
        "rejected_json",
        "open_json",
        "raw_json",
    ),
    "lead_sessions": (
        "host",
        "harness",
        "session_id",
        "role",
        "repo_key",
        "project",
        "cwd",
        "started_at",
        "ended_at",
        "models_json",
        "tokens_json",
        "cost_usd",
        "compactions",
        "human_turns",
        "tool_calls",
        "raw_json",
    ),
    "lead_turns": (
        "host",
        "harness",
        "session_id",
        "turn_id",
        "ts",
        "role",
        "repo_key",
        "excerpt",
        "is_gate_feedback",
    ),
    "usage_entries": (
        "host",
        "session_id",
        "entry_id",
        "source",
        "harness",
        "role",
        "repo_key",
        "ts",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "priced",
        "ask_id",
        "raw_json",
    ),
    "repo_checkouts": ("repo_key", "repo_path", "updated_at"),
    "git_commits": (
        "repo_key",
        "sha",
        "parent_shas_json",
        "ts",
        "subject",
        "is_revert",
        "changed_files_json",
        "added_lines",
        "deleted_lines",
        "merge_base_refs",
    ),
    "gh_prs": (
        "repo_key",
        "number",
        "title",
        "state",
        "author",
        "head_ref",
        "base_ref",
        "merge_commit_sha",
        "commit_shas_json",
        "changed_files_json",
        "closing_issues_json",
        "labels_json",
        "review_count",
        "created_at",
        "updated_at",
        "merged_at",
        "closed_at",
        "reopened_events_json",
        "rework_label_events_json",
        "url",
        "raw_json",
    ),
    "gh_issues": (
        "repo_key",
        "number",
        "title",
        "state",
        "author",
        "labels_json",
        "created_at",
        "updated_at",
        "closed_at",
        "reopened_events_json",
        "rework_label_events_json",
        "url",
        "raw_json",
    ),
    "retro_runs": (
        "run_id",
        "host",
        "since_ts",
        "until_ts",
        "status",
        "created_at",
        "summary_json",
    ),
}

PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "sources": ("host", "source"),
    "hd_events": ("host", "event_id"),
    "hd_reviews": ("host", "review_key"),
    "retro_log_entries": ("host", "entry_key"),
    "lead_sessions": ("host", "harness", "session_id"),
    "lead_turns": ("host", "harness", "session_id", "turn_id"),
    "usage_entries": ("host", "session_id", "entry_id"),
    "repo_checkouts": ("repo_key",),
    "git_commits": ("repo_key", "sha"),
    "gh_prs": ("repo_key", "number"),
    "gh_issues": ("repo_key", "number"),
    "retro_runs": ("run_id",),
}

JSON_COLUMNS: dict[str, tuple[str, ...]] = {
    "models_json": ("models",),
    "tokens_json": ("tokens",),
    "applied_json": ("applied",),
    "rejected_json": ("rejected",),
    "open_json": ("open",),
    "parent_shas_json": ("parent_shas", "parents"),
    "changed_files_json": ("changed_files", "changed", "files"),
    "commit_shas_json": ("commit_shas", "commits"),
    "closing_issues_json": ("closing_issues", "closing"),
    "labels_json": ("labels",),
    "reopened_events_json": ("reopened_events", "reopened"),
    "rework_label_events_json": ("rework_label_events", "rework_labels"),
    "summary_json": ("summary",),
}

ALIASES: dict[str, tuple[str, ...]] = {
    "host": ("host", "hostname"),
    "event_id": ("event_id", "eventId", "id"),
    "event": ("event", "type"),
    "ts": ("ts", "timestamp", "time", "created_at", "date"),
    "lead_session": ("lead_session", "leadSession", "lead"),
    "repo_key": ("repo_key", "repoKey", "repo", "repository"),
    "repo_root": ("repo_root", "repoRoot", "root"),
    "branch": ("branch",),
    "name": ("name",),
    "role": ("role",),
    "harness": ("harness", "agent"),
    "slot": ("slot",),
    "model": ("model", "modelId", "model_id"),
    "thinking": ("thinking", "thinkingLevel", "thinking_level"),
    "review_id": ("review_id", "reviewId", "id_review"),
    "ask_id": ("ask_id", "askId"),
    "status": ("status", "state"),
    "final_outcome": ("final_outcome", "outcome", "finalOutcome"),
    "kind": ("kind",),
    "text": ("text",),
    "review_key": ("review_key", "reviewKey"),
    "head": ("head", "head_sha", "sha"),
    "target": ("target",),
    "entry_key": ("entry_key", "entryKey", "id"),
    "date": ("date",),
    "session_id": ("session_id", "sessionId", "session_uuid", "sessionID", "session"),
    "entry_id": ("entry_id", "entryId", "entry_uuid"),
    "source": ("source",),
    "project": ("project",),
    "cwd": ("cwd", "directory", "dir", "path_dir"),
    "started_at": ("started_at", "startedAt", "start_ts", "time_created", "created_at"),
    "ended_at": ("ended_at", "endedAt", "end_ts", "time_updated", "updated_at"),
    "cost_usd": ("cost_usd", "costUsd", "cost"),
    "compactions": ("compactions", "compaction_count"),
    "human_turns": ("human_turns", "humanTurns", "user_turns"),
    "tool_calls": ("tool_calls", "toolCalls", "tool_call_count"),
    "turn_id": ("turn_id", "turnId"),
    "excerpt": ("excerpt", "text", "content"),
    "is_gate_feedback": ("is_gate_feedback", "gate_feedback", "isGateFeedback"),
    "input_tokens": ("input_tokens", "inputTokens", "input", "prompt_tokens", "promptTokens"),
    "output_tokens": (
        "output_tokens",
        "outputTokens",
        "output",
        "completion_tokens",
        "completionTokens",
    ),
    "cache_read_tokens": (
        "cache_read_tokens",
        "cacheReadTokens",
        "cacheRead",
        "cache_read",
        "cached_input_tokens",
        "cachedTokens",
    ),
    "cache_write_tokens": (
        "cache_write_tokens",
        "cacheWriteTokens",
        "cacheWrite",
        "cache_write",
        "cache_write_input_tokens",
    ),
    "priced": ("priced", "is_priced"),
    "repo_path": ("repo_path", "repoPath", "path"),
    "updated_at": ("updated_at", "updatedAt"),
    "sha": ("sha", "id_sha", "commit_sha"),
    "subject": ("subject", "title", "message"),
    "is_revert": ("is_revert", "isRevert"),
    "added_lines": ("added_lines", "additions", "added"),
    "deleted_lines": ("deleted_lines", "deletions", "deleted"),
    "merge_base_refs": ("merge_base_refs", "mergeBaseRefs"),
    "number": ("number", "num", "id_number"),
    "title": ("title", "subject"),
    "state": ("state", "status"),
    "author": ("author",),
    "head_ref": ("head_ref", "headRef"),
    "base_ref": ("base_ref", "baseRef"),
    "merge_commit_sha": ("merge_commit_sha", "mergeCommitSha", "merge_sha"),
    "review_count": ("review_count", "reviewCount", "reviews"),
    "created_at": ("created_at", "createdAt"),
    "merged_at": ("merged_at", "mergedAt"),
    "closed_at": ("closed_at", "closedAt"),
    "url": ("url",),
    "run_id": ("run_id", "runId", "id"),
    "since_ts": ("since_ts", "since", "sinceTs"),
    "until_ts": ("until_ts", "until", "untilTs"),
    "last_synced_at": ("last_synced_at", "lastSyncedAt", "synced_at"),
    "cursor": ("cursor",),
    "error": ("error",),
}

INT_COLUMNS = frozenset(
    {
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "priced",
        "is_gate_feedback",
        "is_revert",
        "added_lines",
        "deleted_lines",
        "review_count",
        "compactions",
        "human_turns",
        "tool_calls",
        "number",
    }
)
FLOAT_COLUMNS = frozenset({"cost_usd"})
BOUND_COLUMNS = frozenset({"text", "excerpt", "subject", "title", "error", "note", "friction"})
TIMESTAMP_COLUMNS = frozenset(
    {
        "ts",
        "date",
        "started_at",
        "ended_at",
        "last_synced_at",
        "created_at",
        "updated_at",
        "merged_at",
        "closed_at",
        "since_ts",
        "until_ts",
    }
)
_EXCERPT_KEYS = frozenset(
    {
        "text",
        "excerpt",
        "note",
        "friction",
        "message",
        "content",
        "subject",
        "title",
        "error",
        "prompt",
        "input_text",
        "output_text",
    }
)
_TZ_NO_COLON = re.compile(r"([+-]\d{2})(\d{2})$")
_LEADING_INT = re.compile(r"^-?\d+")
_FALLBACK_SECRET = re.compile(
    r"(?i)\b(private[_-]?key|password|passwd|client[_-]?secret|secret|"
    r"access[_-]?token|refresh[_-]?token|id[_-]?token|api[_-]?key|token)"
    r"(\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]\n]+)"
)


def default_host() -> str:
    return os.environ.get("HD_HOST") or socket.gethostname() or "local"


def default_db_path(env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    state = source.get("XDG_STATE_HOME")
    base = Path(state) if state else Path.home() / ".local" / "state"
    return base / "llstack" / "retro.db"


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def now_iso() -> str:
    return format_ts(datetime.now(timezone.utc))


def parse_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, date):
        moment = datetime(value.year, value.month, value.day)
    elif isinstance(value, bool):
        return None
    elif isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 1e11:
            stamp /= 1000.0
        try:
            return datetime.fromtimestamp(stamp, timezone.utc)
        except (OSError, OverflowError, ValueError):
            return None
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            return parse_ts(int(text))
        normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
        normalized = _TZ_NO_COLON.sub(r"\1:\2", normalized)
        try:
            moment = datetime.fromisoformat(normalized)
        except ValueError:
            for fmt in ("%Y-%m-%d %H:%M:%S.%f%z", "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d"):
                try:
                    moment = datetime.strptime(normalized, fmt)
                    break
                except ValueError:
                    continue
            else:
                return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _format_utc(moment: datetime) -> str:
    utc = moment.astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{utc.microsecond:06d}Z"


def format_ts(value: Any) -> str:
    if value is None or value == "":
        return ""
    moment = parse_ts(value)
    if moment is not None:
        return _format_utc(moment)
    if isinstance(value, str):
        return value
    return str(value)


def coerce_since(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (datetime, date)):
        return parse_ts(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return parse_ts(value)
    if isinstance(value, str):
        text = value.strip()
        match = re.fullmatch(r"(\d+)([dhms])", text)
        if match is not None:
            amount = int(match.group(1))
            unit = match.group(2)
            seconds = amount * {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
            return _epoch_minus(seconds)
        return parse_ts(text)
    return parse_ts(value)


def _epoch_minus(seconds: int) -> datetime:
    from datetime import timedelta

    return datetime.now(timezone.utc) - timedelta(seconds=seconds)


def repo_candidates(value: Any) -> list[str]:
    if not isinstance(value, str) or not value.strip():
        return []
    text = value.strip()
    candidates: list[str] = []

    def add(item: str) -> None:
        item = item.strip()
        if item and item not in candidates:
            candidates.append(item)

    add(text)
    add(schema.normalize_repo_key(text))
    cleaned = text.replace("\\", "/").rstrip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    segments = [part for part in cleaned.split("/") if part and part != "."]
    if "://" in cleaned:
        segments = [part for part in segments if part != ""]
        tail = segments[1:] if len(segments) > 1 else segments
        segments = tail
    if len(segments) >= 2:
        add("/".join(segments[-2:]))
    if segments:
        add(segments[-1])
    return candidates


def repo_is_allowed(
    value: Any,
    include_repos: Iterable[str] | None,
    exclude_repos: Iterable[str] | None,
) -> bool:
    include = list(include_repos) if include_repos else []
    exclude = list(exclude_repos) if exclude_repos else []
    if not isinstance(value, str) or not value.strip():
        if exclude and not include:
            return True
        return not include
    candidates = repo_candidates(value)
    if exclude:
        for candidate in candidates:
            if not schema.repo_allowed(candidate, None, exclude):
                return False
    if include:
        return any(schema.repo_allowed(candidate, include, None) for candidate in candidates)
    return True


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        match = _LEADING_INT.match(value.strip())
        return int(match.group(0)) if match else 0
    return 0


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    if isinstance(value, Mapping):
        for key in ("total", "cost_usd", "costUsd", "amount", "usd"):
            if key in value:
                return _as_float(value[key])
    return None


def bound_excerpt_obj(value: Any, key: str | None = None) -> Any:
    if isinstance(value, str):
        return schema.bound_excerpt(value) if key in _EXCERPT_KEYS else value
    if isinstance(value, Mapping):
        return {
            item_key: bound_excerpt_obj(item, item_key if isinstance(item_key, str) else None)
            for item_key, item in value.items()
        }
    if isinstance(value, list):
        return [bound_excerpt_obj(item, key) for item in value]
    if isinstance(value, tuple):
        return tuple(bound_excerpt_obj(item, key) for item in value)
    return value


def _json_text(value: Any, default: str) -> str:
    if value is None:
        return default
    if isinstance(value, str):
        if not value:
            return default
        try:
            parsed: Any = json.loads(value, parse_constant=_reject_constant)
        except (ValueError, TypeError):
            stripped = value.strip()
            if stripped.startswith(("{", "[")):
                return default
            redacted_text = _FALLBACK_SECRET.sub(r"\1\2[REDACTED]", schema.redact_text(value))
            return schema.bound_excerpt(redacted_text)
        redacted = bound_excerpt_obj(schema.redact_obj(parsed))
        return json.dumps(redacted, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    redacted_any = bound_excerpt_obj(schema.redact_obj(value))
    return json.dumps(redacted_any, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _repo_segments(value: str) -> list[str]:
    text = value.strip().replace("\\", "/")
    if "://" in text:
        text = text.split("://", 1)[1]
        text = text.split("/", 1)[1] if "/" in text else text
    elif "@" in text and ":" in text:
        text = text.split(":", 1)[1]
    if text.endswith(".git") and len(text) > 4:
        text = text[:-4]
    return [part for part in text.strip("/").split("/") if part and part != "."]


def best_repo_key(values: Iterable[Any]) -> str:
    best = ""
    best_score = -1
    flat: list[Any] = []
    for value in values:
        if isinstance(value, (list, tuple)):
            flat.extend(value)
        elif isinstance(value, Mapping):
            for nested_key in ("path", "uri", "url", "cwd", "repo_key", "repository", "repo"):
                if nested_key in value:
                    flat.append(value[nested_key])
        else:
            flat.append(value)
    for value in flat:
        if not isinstance(value, str) or not value.strip():
            continue
        normalized = schema.normalize_repo_key(value) or value.strip()
        segments = _repo_segments(value)
        candidates: list[tuple[int, str]] = [
            (3, normalized if "/" in normalized else ""),
            (2, "/".join(segments[-2:]) if len(segments) >= 2 else ""),
            (1, normalized),
        ]
        for score, candidate in candidates:
            if candidate and score > best_score:
                best = candidate
                best_score = score
    return best


_REPO_VALUE_KEYS = (
    "repo_key",
    "repoKey",
    "repository",
    "repo",
    "repo_root",
    "repoRoot",
    "project",
    "root",
    "cwd",
    "directory",
    "dir",
    "path_dir",
    "workspace",
    "worktree",
)


def _parsed_json_mapping(value: Any) -> Mapping[str, Any] | None:
    if isinstance(value, Mapping):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed: Any = json.loads(value, parse_constant=_reject_constant)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None


def repo_values_from_row(row: Mapping[str, Any]) -> list[Any]:
    values: list[Any] = []
    for key in _REPO_VALUE_KEYS:
        if key in row and row[key] not in (None, ""):
            values.append(row[key])
    for nested_key in ("raw", "raw_json"):
        nested = _parsed_json_mapping(row.get(nested_key))
        if nested is not None:
            for key in _REPO_VALUE_KEYS:
                if key in nested and nested[key] not in (None, ""):
                    values.append(nested[key])
    return values


def best_repo_key_from_row(row: Mapping[str, Any]) -> str:
    return best_repo_key(repo_values_from_row(row))


def _expanded_repo_set(values: Iterable[Any]) -> set[str]:
    expanded: set[str] = set()
    for value in values:
        if isinstance(value, str):
            expanded.update(repo_candidates(value))
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str):
                    expanded.update(repo_candidates(item))
    return expanded


def _qualified_repo_keys(values: Iterable[Any]) -> set[str]:
    qualified: set[str] = set()
    for value in values:
        items = value if isinstance(value, (list, tuple)) else (value,)
        for item in items:
            if isinstance(item, str):
                normalized = schema.normalize_repo_key(item)
                if "/" in normalized:
                    qualified.add(normalized)
    return qualified


def repo_values_overlap(values: Iterable[Any], others: Iterable[Any]) -> bool:
    qualified_values = _qualified_repo_keys(values)
    qualified_others = _qualified_repo_keys(others)
    if qualified_values and qualified_others:
        return bool(qualified_values & qualified_others)
    return bool(_expanded_repo_set(values) & _expanded_repo_set(others))


def _merged_view(row: Mapping[str, Any]) -> dict[str, Any]:
    view: dict[str, Any] = {str(key): item for key, item in row.items()}
    for nested_key in ("usage", "tokens"):
        nested = view.get(nested_key)
        if isinstance(nested, Mapping):
            for key, item in nested.items():
                view.setdefault(str(key), item)
            cache = nested.get("cache")
            if isinstance(cache, Mapping):
                for key, item in cache.items():
                    view.setdefault(f"cache_{key}", item)
                    view.setdefault(str(key), item)
    return view


def _pick(view: Mapping[str, Any], column: str) -> Any:
    names = (column,) + ALIASES.get(column, ())
    extra: tuple[str, ...] = ()
    if column in JSON_COLUMNS:
        extra = JSON_COLUMNS[column]
    for name in names + extra:
        if name in view and view[name] is not None:
            return view[name]
    return None


def _text_value(raw: Any) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, Mapping):
        for key in ("text", "content", "value", "message"):
            if key in raw:
                return _text_value(raw[key])
        return ""
    if isinstance(raw, list):
        parts = [_text_value(item) for item in raw]
        return "".join(parts)
    return str(raw)


def normalize_row(
    table: str, row: Mapping[str, Any], default_host_value: str = ""
) -> dict[str, Any]:
    view = _merged_view(row)
    if "raw_json" not in view and isinstance(view.get("raw"), Mapping):
        view["raw_json"] = view["raw"]
    normalized: dict[str, Any] = {}
    for column in TABLE_COLUMNS[table]:
        if column in JSON_COLUMNS or column == "raw_json":
            continue
        value = _pick(view, column)
        if column == "text" and (value is None or value == ""):
            for key in ("note", "friction", "message"):
                if key in view:
                    value = _text_value(view[key])
                    break
        if column == "excerpt" and (value is None or value == ""):
            value = _text_value(view.get("content"))
        if column == "repo_key" and (value is None or value == ""):
            for key in ("repo_root", "project", "root", "cwd", "directory", "dir", "workspace"):
                candidate = view.get(key)
                if isinstance(candidate, str) and candidate:
                    value = candidate
                    break
                if isinstance(candidate, list) and candidate:
                    value = str(candidate[0])
                    break
        if column == "session_id" and table == "usage_entries" and (value is None or value == ""):
            value = view.get("session_uuid")
        if column == "entry_id" and table == "usage_entries" and (value is None or value == ""):
            value = view.get("id")
        if column == "model" and isinstance(value, Mapping):
            value = value.get("id") or value.get("modelID") or value.get("name") or ""
        if column == "review_id" and table == "hd_reviews" and (value is None or value == ""):
            value = view.get("id")
        if column == "number" and isinstance(value, str) and value.isdigit():
            value = int(value)
        normalized[column] = value
    if "host" in normalized and TABLE_COLUMNS[table].count("host"):
        host_value = normalized.get("host")
        if (host_value is None or host_value == "") and default_host_value:
            normalized["host"] = default_host_value
    if "repo_key" in normalized:
        repo_value = normalized.get("repo_key")
        if isinstance(repo_value, str):
            normalized["repo_key"] = schema.normalize_repo_key(repo_value) or repo_value
        elif repo_value is None:
            normalized["repo_key"] = ""
    for column in TABLE_COLUMNS[table]:
        if column in JSON_COLUMNS:
            raw_value = _pick(view, column)
            normalized[column] = raw_value
        elif column == "raw_json":
            raw_value = _pick(view, column)
            if raw_value is None and isinstance(view.get("raw"), (Mapping, list)):
                raw_value = view.get("raw")
            normalized[column] = raw_value
    return normalized


def _finalize_value(table: str, column: str, value: Any) -> Any:
    if column in JSON_COLUMNS:
        default = "[]" if column not in ("tokens_json", "summary_json") else "{}"
        if column == "tokens_json":
            default = "{}"
        return _json_text(value, default)
    if column == "raw_json":
        return _json_text(value, "{}")
    if column in INT_COLUMNS:
        return _as_int(value)
    if column in FLOAT_COLUMNS:
        return _as_float(value)
    if column in TIMESTAMP_COLUMNS:
        if value is None or value == "":
            return None if table == "hd_reviews" and column == "ts" else ""
        raw_text = _text_value(value) if isinstance(value, (Mapping, list, tuple)) else str(value)
        return format_ts(schema.redact_text(raw_text))
    if value is None:
        return None if column == "cost_usd" else ""
    if isinstance(value, (Mapping, list, tuple)):
        value = _text_value(value)
    text_value = ("true" if value else "false") if isinstance(value, bool) else str(value)
    redacted = schema.redact_text(text_value)
    if column in BOUND_COLUMNS:
        redacted = schema.bound_excerpt(redacted)
    return redacted


_PRECEDENCE_CASE = (
    "CASE {alias}.source "
    "WHEN 'hd_journal' THEN 3 WHEN 'hd_pi_session' THEN 2 "
    "WHEN 'pi_session' THEN 1 WHEN 'agy' THEN 1 WHEN 'codex' THEN 1 "
    "WHEN 'opencode' THEN 1 ELSE 1 END"
)


class RetroStore:
    def __init__(
        self,
        path: str | Path | sqlite3.Connection | Mapping[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
        *,
        include_repos: Iterable[str] | None = None,
        exclude_repos: Iterable[str] | None = None,
        host: str | None = None,
    ) -> None:
        self._tx_depth = 0
        self._session_row_cache: dict[tuple[str, str, str], dict[str, Any] | None] = {}
        self.include_repos: list[str] = list(include_repos) if include_repos else []
        self.exclude_repos: list[str] = list(exclude_repos) if exclude_repos else []
        self.host = host or ""
        resolved_conn = conn
        resolved_path: str | Path | None = None
        if isinstance(path, sqlite3.Connection):
            resolved_conn = path
        elif isinstance(path, Mapping):
            cfg = path
            if not self.host:
                host_value = cfg.get("host") or cfg.get("hostname")
                self.host = str(host_value) if host_value else ""
            if not self.include_repos:
                inc = cfg.get("include_repos") or cfg.get("include") or []
                self.include_repos = [str(x) for x in inc] if isinstance(inc, list) else []
            if not self.exclude_repos:
                exc = cfg.get("exclude_repos") or cfg.get("exclude") or []
                self.exclude_repos = [str(x) for x in exc] if isinstance(exc, list) else []
            raw_path = cfg.get("db_path") or cfg.get("database") or cfg.get("state_path")
            if isinstance(raw_path, (str, Path)):
                resolved_path = raw_path
            raw_conn = cfg.get("conn") or cfg.get("connection")
            if isinstance(raw_conn, sqlite3.Connection):
                resolved_conn = raw_conn
            store_value = cfg.get("store")
            if isinstance(store_value, sqlite3.Connection):
                resolved_conn = store_value
        elif isinstance(path, (str, Path)):
            resolved_path = path
        if resolved_conn is None:
            target: str | Path = resolved_path if resolved_path is not None else default_db_path()
            if isinstance(target, (str, Path)) and str(target) != ":memory:":
                Path(target).parent.mkdir(parents=True, exist_ok=True)
            resolved_conn = schema.connect_db(target)
            self.path: str | Path | None = target
        else:
            self.path = resolved_path
        self.conn: sqlite3.Connection = resolved_conn
        with suppress(sqlite3.Error):
            self.conn.isolation_level = None
        schema.init_db(self.conn)
        if not self.host:
            self.host = default_host()

    @classmethod
    def open(cls, path: str | Path | None = None, **kwargs: Any) -> RetroStore:
        return cls(path, **kwargs)

    @classmethod
    def from_conn(cls, conn: sqlite3.Connection, **kwargs: Any) -> RetroStore:
        return cls(conn, **kwargs)

    @classmethod
    def default_path(cls, env: Mapping[str, str] | None = None) -> Path:
        return default_db_path(env)

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> RetroStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        if self._tx_depth > 0:
            self._tx_depth += 1
            try:
                yield
            finally:
                self._tx_depth -= 1
            return
        self._tx_depth = 1
        savepoint = False
        own = not self.conn.in_transaction
        try:
            if own:
                self.conn.execute("BEGIN IMMEDIATE")
            else:
                self.conn.execute("SAVEPOINT retro_tx")
                savepoint = True
            try:
                yield
            except BaseException:
                if savepoint:
                    self.conn.execute("ROLLBACK TO retro_tx")
                    self.conn.execute("RELEASE retro_tx")
                elif own and self.conn.in_transaction:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                if savepoint:
                    self.conn.execute("RELEASE retro_tx")
                elif own and self.conn.in_transaction:
                    self.conn.execute("COMMIT")
        finally:
            self._tx_depth = 0

    def _lookup_session_row(
        self, host: str, session_id: str, harness: str = ""
    ) -> dict[str, Any] | None:
        if not session_id:
            return None
        normalized_harness = "pi" if harness == "pi_rpc" else harness
        cache_key = (host, normalized_harness, session_id)
        if cache_key in self._session_row_cache:
            cached = self._session_row_cache[cache_key]
            return dict(cached) if cached is not None else None
        columns = ("host", "harness", "session_id", "role", "repo_key", "project", "cwd")
        try:
            row: Any = None
            if normalized_harness:
                row = self.conn.execute(
                    "SELECT host, harness, session_id, role, repo_key, project, cwd "
                    "FROM lead_sessions WHERE host=? AND harness=? AND session_id=?",
                    (host, normalized_harness, session_id),
                ).fetchone()
            else:
                row = self.conn.execute(
                    "SELECT host, harness, session_id, role, repo_key, project, cwd "
                    "FROM lead_sessions WHERE host=? AND session_id=?",
                    (host, session_id),
                ).fetchone()
        except sqlite3.Error:
            return None
        result = dict(zip(columns, row)) if row is not None else None
        self._session_row_cache[cache_key] = result
        return dict(result) if result is not None else None

    def _expanded_repo_candidates(self, values: Iterable[Any]) -> list[str]:
        expanded: list[str] = []
        for candidate in values:
            if isinstance(candidate, list):
                for item in candidate:
                    if isinstance(item, str):
                        expanded.extend(repo_candidates(item))
            elif isinstance(candidate, Mapping):
                nested_values = repo_values_from_row(candidate)
                for item in nested_values:
                    if isinstance(item, str):
                        expanded.extend(repo_candidates(item))
            elif isinstance(candidate, str) and candidate:
                expanded.extend(repo_candidates(candidate))
        return expanded

    def _values_repo_allowed(self, expanded: list[str]) -> bool | None:
        if not expanded:
            return None
        if self.exclude_repos and any(
            not schema.repo_allowed(c, None, self.exclude_repos) for c in expanded
        ):
            return False
        return not (
            self.include_repos
            and not any(schema.repo_allowed(c, self.include_repos, None) for c in expanded)
        )

    def _allowed_for_row(
        self, table: str, raw: Mapping[str, Any], normalized: Mapping[str, Any]
    ) -> bool:
        if not self.include_repos and not self.exclude_repos:
            return True
        if "repo_key" not in TABLE_COLUMNS[table]:
            return True
        session_ok: bool | None = None
        if table in ("lead_turns", "usage_entries"):
            session_row = self._lookup_session_row(
                str(normalized.get("host") or self.host or ""),
                str(normalized.get("session_id") or ""),
                str(normalized.get("harness") or ""),
            )
            if session_row is not None:
                expanded_session = self._expanded_repo_candidates(repo_values_from_row(session_row))
                session_ok = self._values_repo_allowed(expanded_session)
                if session_ok is False:
                    return False
        candidates: list[Any] = repo_values_from_row(raw)
        if normalized.get("repo_key"):
            candidates.append(normalized["repo_key"])
        expanded = self._expanded_repo_candidates(candidates)
        row_ok = self._values_repo_allowed(expanded)
        if row_ok is not None:
            return row_ok
        if session_ok is not None:
            return session_ok
        return not self.include_repos

    def _upsert(self, table: str, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        if isinstance(rows, Mapping):
            items: list[Mapping[str, Any]] = [rows]
        else:
            items = list(rows)
        columns = TABLE_COLUMNS[table]
        pk = PRIMARY_KEYS[table]
        placeholders = ", ".join("?" for _ in columns)
        column_sql = ", ".join(columns)
        if table == "usage_entries":
            update_cols = [c for c in columns if c not in pk]
            set_sql = ", ".join(f"{c}=excluded.{c}" for c in update_cols)
            existing_prec = _PRECEDENCE_CASE.format(alias="usage_entries")
            excluded_prec = _PRECEDENCE_CASE.format(alias="excluded")
            sql = (
                f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders}) "
                f"ON CONFLICT({', '.join(pk)}) DO UPDATE SET {set_sql} "
                f"WHERE ({excluded_prec}) >= ({existing_prec})"
            )
        elif table == "lead_sessions":
            normalized_cwd = "replace(lead_sessions.cwd, char(92), '/')"
            special: dict[str, str] = {
                "role": (
                    "CASE WHEN excluded.role='lead' "
                    "AND excluded.harness IN ('pi', 'pi_rpc') "
                    "AND lead_sessions.role='hd_worker' "
                    f"AND (instr({normalized_cwd}, '/worktrees/') > 0 "
                    f"OR instr({normalized_cwd}, '/-wt-') > 0 "
                    f"OR substr(rtrim({normalized_cwd}, '/'), -10) = '/worktrees') "
                    "AND NOT EXISTS (SELECT 1 FROM usage_entries "
                    "WHERE usage_entries.host=lead_sessions.host "
                    "AND usage_entries.session_id=lead_sessions.session_id "
                    "AND usage_entries.source IN ('hd_pi_session', 'hd_journal')) "
                    "THEN excluded.role "
                    "WHEN excluded.role='hd_worker' OR lead_sessions.role='hd_worker' "
                    "THEN 'hd_worker' ELSE excluded.role END"
                ),
                "started_at": (
                    "CASE WHEN excluded.started_at='' THEN lead_sessions.started_at "
                    "WHEN lead_sessions.started_at='' THEN excluded.started_at "
                    "WHEN excluded.started_at < lead_sessions.started_at THEN excluded.started_at "
                    "ELSE lead_sessions.started_at END"
                ),
                "ended_at": (
                    "CASE WHEN excluded.ended_at='' THEN lead_sessions.ended_at "
                    "WHEN lead_sessions.ended_at='' THEN excluded.ended_at "
                    "WHEN excluded.ended_at > lead_sessions.ended_at THEN excluded.ended_at "
                    "ELSE lead_sessions.ended_at END"
                ),
            }
            update_cols_s = [c for c in columns if c not in pk]
            set_sql_s = ", ".join(f"{c}={special.get(c, 'excluded.' + c)}" for c in update_cols_s)
            sql = (
                f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders}) "
                f"ON CONFLICT({', '.join(pk)}) DO UPDATE SET {set_sql_s}"
            )
        else:
            update_cols = [c for c in columns if c not in pk]
            if update_cols:
                set_sql = ", ".join(f"{c}=excluded.{c}" for c in update_cols)
                sql = (
                    f"INSERT INTO {table} ({column_sql}) VALUES ({placeholders}) "
                    f"ON CONFLICT({', '.join(pk)}) DO UPDATE SET {set_sql}"
                )
            else:
                sql = f"INSERT OR IGNORE INTO {table} ({column_sql}) VALUES ({placeholders})"
        params_list: list[tuple[Any, ...]] = []
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            normalized = normalize_row(table, raw, default_host_value=self.host)
            if table in ("lead_turns", "usage_entries"):
                session_row = self._lookup_session_row(
                    str(normalized.get("host") or self.host or ""),
                    str(normalized.get("session_id") or ""),
                    str(normalized.get("harness") or ""),
                )
                if session_row is not None:
                    best = best_repo_key_from_row(session_row)
                    explicit_values: list[Any] = repo_values_from_row(raw)
                    if normalized.get("repo_key"):
                        explicit_values.append(normalized["repo_key"])
                    if (
                        best
                        and "/" in best
                        and (not explicit_values or repo_values_overlap([best], explicit_values))
                    ):
                        normalized["repo_key"] = best
                    if table == "usage_entries" and session_row.get("role") == "hd_worker":
                        normalized["role"] = "hd_worker"
            if not self._allowed_for_row(table, raw, normalized):
                continue
            skip = False
            for key_column in pk:
                value = normalized.get(key_column)
                if value is None or value == "":
                    skip = True
                    break
            if skip:
                continue
            params = tuple(_finalize_value(table, col, normalized.get(col)) for col in columns)
            params_list.append(params)
        if not params_list:
            if table == "lead_sessions":
                self._session_row_cache.clear()
            return 0
        if self._tx_depth > 0 or self.conn.in_transaction:
            self.conn.executemany(sql, params_list)
        else:
            with self.transaction():
                self.conn.executemany(sql, params_list)
        if table == "lead_sessions":
            self._session_row_cache.clear()
        return len(params_list)

    def upsert_sources(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("sources", rows)

    def upsert_source(self, row: Mapping[str, Any]) -> int:
        return self._upsert("sources", row)

    def record_source(
        self,
        host: str,
        source: str,
        status: str,
        *,
        last_synced_at: str = "",
        cursor: str = "",
        error: str = "",
        preserve_times: bool = False,
    ) -> None:
        safe_error = schema.bound_excerpt(schema.redact_text(error))
        if preserve_times:
            existing = self.conn.execute(
                "SELECT last_synced_at, cursor FROM sources WHERE host=? AND source=?",
                (host, source),
            ).fetchone()
            kept_synced = str(existing[0]) if existing else last_synced_at
            kept_cursor = str(existing[1]) if existing else cursor
            row: dict[str, Any] = {
                "host": host,
                "source": source,
                "status": status,
                "last_synced_at": kept_synced,
                "cursor": kept_cursor,
                "error": safe_error,
            }
        else:
            row = {
                "host": host,
                "source": source,
                "status": status,
                "last_synced_at": last_synced_at or now_iso(),
                "cursor": cursor,
                "error": safe_error,
            }
        self.upsert_sources(row)

    def upsert_hd_events(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("hd_events", rows)

    def upsert_hd_reviews(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("hd_reviews", rows)

    def upsert_retro_log_entries(
        self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]
    ) -> int:
        return self._upsert("retro_log_entries", rows)

    def upsert_lead_sessions(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("lead_sessions", rows)

    def upsert_lead_turns(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("lead_turns", rows)

    def upsert_usage_entries(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("usage_entries", rows)

    def upsert_repo_checkouts(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("repo_checkouts", rows)

    def upsert_git_commits(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("git_commits", rows)

    def upsert_gh_prs(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("gh_prs", rows)

    def upsert_gh_issues(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("gh_issues", rows)

    def upsert_retro_runs(self, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert("retro_runs", rows)

    def upsert_rows(self, table: str, rows: Iterable[Mapping[str, Any]] | Mapping[str, Any]) -> int:
        return self._upsert(table, rows)

    def fetch_all(self, table: str, host: str | None = None) -> list[dict[str, Any]]:
        columns = TABLE_COLUMNS[table]
        if host is not None and "host" in columns:
            cursor = self.conn.execute(
                f"SELECT {', '.join(columns)} FROM {table} WHERE host=?", (host,)
            )
        else:
            cursor = self.conn.execute(f"SELECT {', '.join(columns)} FROM {table}")
        return [dict(zip(columns, row)) for row in cursor.fetchall()]
