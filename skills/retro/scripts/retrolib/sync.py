from __future__ import annotations

import contextlib
import inspect
import json
import math
import os
import shlex
import sqlite3
import subprocess
import sys
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Any, TextIO

from . import adapters, git_gh, schema
from .store import (
    PRIMARY_KEYS,
    RetroStore,
    best_repo_key_from_row,
    bound_excerpt_obj,
    coerce_since,
    default_db_path,
    default_host,
    format_ts,
    normalize_row,
    parse_ts,
    repo_candidates,
    repo_is_allowed,
    repo_values_from_row,
    repo_values_overlap,
)


class SyncResult(dict[str, Any]):
    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError:
            raise AttributeError(name) from None


class ExportResult(int):
    _records: list[dict[str, Any]]
    data_count: int

    def __new__(cls, records: list[dict[str, Any]], data_count: int) -> ExportResult:
        obj = int.__new__(cls, data_count)
        obj._records = records
        obj.data_count = data_count
        return obj

    @property
    def records(self) -> list[dict[str, Any]]:
        return self._records

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._records)

    def __len__(self) -> int:
        return len(self._records)

    def __getitem__(self, index: Any) -> Any:
        return self._records[index]

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, (list, tuple)):
            return self._records == list(other)
        if isinstance(other, int) and not isinstance(other, bool):
            return int(self) == other
        return False

    __hash__ = int.__hash__


def _expand(value: Any) -> str:
    return str(Path(value).expanduser()) if isinstance(value, (str, Path)) else str(value)


def _str_list(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None and str(item) != ""]
    if isinstance(value, str) and value:
        return [value]
    return []


def _reject_constant(value: str) -> Any:
    raise ValueError(f"invalid JSON constant: {value}")


def _parse_float_strict(text: str) -> float:
    value = float(text)
    if math.isinf(value) or math.isnan(value):
        raise ValueError("non-finite JSON number")
    return value


def _json_loads_strict(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_constant, parse_float=_parse_float_strict)


def _transform_json_string_fields(value: Any, strict: bool) -> Any:
    if isinstance(value, Mapping):
        transformed: dict[Any, Any] = {}
        for key, item in value.items():
            if (
                isinstance(key, str)
                and isinstance(item, str)
                and item.strip()
                and (key in ("raw_json", "raw") or key.endswith("_json"))
            ):
                stripped = item.strip()
                try:
                    transformed[key] = _json_loads_strict(item)
                except ValueError:
                    if strict and (key == "raw_json" or stripped.startswith(("{", "["))):
                        raise
                    if not strict and stripped.startswith(("{", "[")):
                        transformed[key] = {}
                    else:
                        transformed[key] = item
                continue
            transformed[key] = _transform_json_string_fields(item, strict)
        return transformed
    if isinstance(value, list):
        return [_transform_json_string_fields(item, strict) for item in value]
    if isinstance(value, tuple):
        return tuple(_transform_json_string_fields(item, strict) for item in value)
    return value


def _default_config_path() -> Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = Path(xdg) if xdg else Path.home() / ".config"
    return base / "llstack" / "retro.json"


def _read_config_file(path: Path, data: dict[str, Any]) -> None:
    try:
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("invalid config json") from error
    if isinstance(parsed, Mapping):
        data.update({str(k): v for k, v in parsed.items()})
    elif parsed is not None:
        raise ValueError("invalid config json")


def _positive_timeout(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _normalize_remote(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        name = raw.get("name") or raw.get("host") or raw.get("id") or ""
        ssh = raw.get("ssh") or raw.get("ssh_target") or raw.get("target") or ""
        collector = (
            raw.get("collector_cmd")
            or raw.get("collector")
            or raw.get("collector_command")
            or raw.get("command")
            or raw.get("cmd")
            or ""
        )
        normalized: dict[str, Any] = {
            "name": str(name),
            "ssh": str(ssh),
            "collector_cmd": str(collector),
        }
        timeout_value = _positive_timeout(raw.get("timeout"))
        if timeout_value is not None:
            normalized["timeout"] = timeout_value
        return normalized
    if isinstance(raw, str):
        return {"name": raw, "ssh": raw, "collector_cmd": ""}
    name_attr = getattr(raw, "name", "")
    ssh_attr = getattr(raw, "ssh", "")
    collector_attr = getattr(raw, "collector_cmd", "") or getattr(raw, "collector", "")
    normalized_attr: dict[str, Any] = {
        "name": str(name_attr),
        "ssh": str(ssh_attr),
        "collector_cmd": str(collector_attr),
    }
    attr_timeout = _positive_timeout(getattr(raw, "timeout", None))
    if attr_timeout is not None:
        normalized_attr["timeout"] = attr_timeout
    return normalized_attr


def load_config(
    config_path: Any = None,
    overrides: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if isinstance(config_path, Mapping):
        data.update({str(k): v for k, v in config_path.items()})
    elif config_path is not None:
        path = Path(str(config_path))
        if path.is_file():
            _read_config_file(path, data)
    else:
        default_path = _default_config_path()
        if default_path.is_file():
            _read_config_file(default_path, data)
    merged: dict[str, Any] = dict(data)
    if isinstance(overrides, Mapping):
        merged.update({str(k): v for k, v in overrides.items()})
    merged.update(kwargs)

    paths_raw = merged.get("paths") if isinstance(merged.get("paths"), Mapping) else {}
    paths: dict[str, Any] = {
        "hd_cache": str(_default_hd_cache()),
        "pi_sessions": str(_default_pi_sessions()),
        "agy_dir": str(_default_agy_dir()),
        "codex_dir": str(_default_codex_dir()),
        "opencode_db": str(_default_opencode_db()),
        "retro_log": str(_default_retro_log_paths()[0]),
    }
    if isinstance(paths_raw, Mapping):
        for key, value in paths_raw.items():
            if value is not None:
                paths[str(key)] = _expand(value)
    for key in list(paths.keys()):
        if key in merged and merged[key] is not None:
            paths[key] = _expand(merged[key])
    for key in ("hd_cache", "pi_sessions", "agy_dir", "codex_dir", "opencode_db", "retro_log"):
        if key in merged and merged[key] is not None:
            paths[key] = _expand(merged[key])

    host_value = merged.get("host") or merged.get("hostname") or default_host()
    remotes_raw = merged.get("remotes") or []
    remotes: list[dict[str, Any]] = []
    if isinstance(remotes_raw, (list, tuple)):
        for item in remotes_raw:
            remotes.append(_normalize_remote(item))
    db_path_value = merged.get("db_path") or merged.get("database") or merged.get("state_path")
    if db_path_value is None and isinstance(paths_raw, Mapping):
        db_path_value = paths_raw.get("db_path") or paths_raw.get("db") or paths_raw.get("database")
    config: dict[str, Any] = {
        "host": str(host_value),
        "remotes": remotes,
        "repo_roots": _str_list(merged.get("repo_roots") or merged.get("roots")),
        "include_repos": _str_list(
            merged.get("include_repos") or merged.get("include") or merged.get("includes")
        ),
        "exclude_repos": _str_list(
            merged.get("exclude_repos") or merged.get("exclude") or merged.get("excludes")
        ),
        "paths": paths,
        "db_path": _expand(db_path_value) if db_path_value is not None else str(default_db_path()),
    }
    for preserved in ("store", "conn", "connection", "db_conn", "remote_timeout"):
        if preserved in merged:
            config[preserved] = merged[preserved]
    return config


def _default_hd_cache() -> Path:
    return adapters._default_hd_cache()


def _default_pi_sessions() -> Path:
    return adapters._default_pi_sessions()


def _default_agy_dir() -> Path:
    return adapters._default_agy_dir()


def _default_codex_dir() -> Path:
    return adapters._default_codex_dir()


def _default_opencode_db() -> Path:
    return adapters._default_opencode_db()


def _default_retro_log_paths() -> list[Path]:
    return adapters._default_retro_log_paths()


def normalize_config(config: Any = None, **kwargs: Any) -> dict[str, Any]:
    if config is None:
        return load_config(None, None, **kwargs)
    if isinstance(config, Mapping):
        return load_config(None, config, **kwargs)
    if isinstance(config, (str, Path)):
        return load_config(config, None, **kwargs)
    data: dict[str, Any] = {}
    for key in (
        "host",
        "remotes",
        "repo_roots",
        "include_repos",
        "exclude_repos",
        "paths",
        "db_path",
        "remote_timeout",
    ):
        if hasattr(config, key):
            data[key] = getattr(config, key)
    data.update(kwargs)
    return load_config(None, data)


def _as_store(store_arg: Any, cfg: Mapping[str, Any]) -> RetroStore:
    if isinstance(store_arg, RetroStore):
        return store_arg
    if isinstance(store_arg, sqlite3.Connection):
        return RetroStore(store_arg)
    if isinstance(store_arg, (str, Path)):
        return RetroStore(store_arg)
    if isinstance(store_arg, Mapping):
        return RetroStore(store_arg)
    for key in ("store", "conn", "connection", "db_conn"):
        candidate = cfg.get(key)
        if isinstance(candidate, RetroStore):
            return candidate
        if isinstance(candidate, sqlite3.Connection):
            return RetroStore(candidate)
        if isinstance(candidate, (str, Path)):
            return RetroStore(candidate)
    db_path = cfg.get("db_path")
    return RetroStore(db_path if isinstance(db_path, (str, Path)) else default_db_path())


def _effective_since(since: Any, lookback_since: Any) -> datetime | None:
    chosen = lookback_since if lookback_since is not None else since
    return coerce_since(chosen)


def _filter_dated(
    rows: Iterable[Mapping[str, Any]], since: datetime | None, key: str = "ts"
) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for row in rows:
        if since is None:
            kept.append(dict(row))
            continue
        moment = parse_ts(row.get(key))
        if moment is None or moment >= since:
            kept.append(dict(row))
    return kept


def sync_local(
    store: Any = None,
    config: Any = None,
    since: Any = None,
    lookback_since: Any = None,
    **kwargs: Any,
) -> SyncResult:
    if isinstance(store, Mapping) and isinstance(config, (str, datetime, date)):
        if since is None:
            since = config
        config = store
        store = None
    elif isinstance(config, (str, datetime, date)) and since is None:
        since = config
        config = None
    if "cfg" in kwargs and config is None:
        config = kwargs.pop("cfg")
    else:
        kwargs.pop("cfg", None)
    if "since" in kwargs and since is None:
        since = kwargs.pop("since")
    if "lookback_since" in kwargs and lookback_since is None:
        lookback_since = kwargs.pop("lookback_since")
    extra_filters: dict[str, Any] = {}
    for key in ("include_repos", "exclude_repos", "host"):
        if key in kwargs:
            extra_filters[key] = kwargs.pop(key)
    cfg = normalize_config(config, **extra_filters)
    host = str(cfg.get("host") or default_host())
    include: list[str] = list(cfg.get("include_repos") or [])
    exclude: list[str] = list(cfg.get("exclude_repos") or [])
    paths: dict[str, Any] = dict(cfg.get("paths") or {})
    effective = _effective_since(since, lookback_since)
    store_obj = _as_store(store, cfg)
    synced_at = _now_iso()

    adapter_calls: list[tuple[str, Any]] = [
        ("hd", adapters.parse_hd),
        ("pi", adapters.parse_pi),
        ("agy", adapters.parse_agy),
        ("codex", adapters.parse_codex),
        ("opencode", adapters.parse_opencode),
    ]
    results: dict[str, dict[str, Any]] = {}
    hd_known_ids: set[str] = set()
    for name, func in adapter_calls:
        path_key = {
            "pi": "pi_sessions",
            "agy": "agy_dir",
            "codex": "codex_dir",
            "opencode": "opencode_db",
            "hd": "hd_cache",
        }[name]
        try:
            if name == "hd":
                outcome = func(
                    paths.get(path_key),
                    host=host,
                    include_repos=include,
                    exclude_repos=exclude,
                    since=effective,
                    lookback_since=lookback_since,
                    retro_log=_retro_log_paths(cfg),
                )
            elif name == "pi":
                outcome = func(
                    paths.get(path_key),
                    host=host,
                    include_repos=include,
                    exclude_repos=exclude,
                    since=effective,
                    hd_session_ids=hd_known_ids,
                )
            else:
                outcome = func(
                    paths.get(path_key),
                    host=host,
                    include_repos=include,
                    exclude_repos=exclude,
                    since=effective,
                )
            results[name] = outcome if isinstance(outcome, dict) else {}
            if name == "hd":
                for session_entry in results[name].get("lead_sessions") or []:
                    if isinstance(session_entry, Mapping) and session_entry.get("session_id"):
                        hd_known_ids.add(str(session_entry["session_id"]))
                for known_id in results[name].get("hd_session_ids") or []:
                    if known_id:
                        hd_known_ids.add(str(known_id))
        except Exception as error:  # noqa: BLE001 - one bad source must not abort others
            results[name] = {
                "status": "missing",
                "error": schema.bound_excerpt(schema.redact_text(str(error))),
                "hd_events": [],
                "hd_reviews": [],
                "retro_log_entries": [],
                "lead_sessions": [],
                "lead_turns": [],
                "usage_entries": [],
            }
        if results[name].get("status") not in ("ok", "missing", "offline"):
            results[name]["status"] = "missing"

    def rows_for(names: Iterable[str], table: str) -> list[dict[str, Any]]:
        combined: list[dict[str, Any]] = []
        for item_name in names:
            part = results.get(item_name, {}).get(table)
            if isinstance(part, list):
                for entry in part:
                    if isinstance(entry, Mapping):
                        combined.append(dict(entry))
        return combined

    adapter_order = ["pi", "agy", "codex", "opencode", "hd"]
    hd_events = _filter_dated(rows_for(adapter_order, "hd_events"), effective)
    hd_reviews = rows_for(adapter_order, "hd_reviews")
    retro_entries = rows_for(adapter_order, "retro_log_entries")
    if lookback_since is not None:
        retro_entries = _filter_dated(retro_entries, coerce_since(lookback_since))
    lead_turns_all = _filter_dated(rows_for(adapter_order, "lead_turns"), effective)
    usage_all = _filter_dated(rows_for(adapter_order, "usage_entries"), effective)
    all_session_rows = rows_for(adapter_order, "lead_sessions")
    session_decision: dict[str, tuple[bool, str]] = {}
    session_decision_by_harness: dict[tuple[str, str], tuple[bool, str]] = {}
    for session_row in all_session_rows:
        sid_value = str(session_row.get("session_id") or "")
        if not sid_value:
            continue
        decision = (
            _repo_filter_ok(session_row, include, exclude),
            best_repo_key_from_row(session_row),
        )
        session_decision[sid_value] = decision
        session_decision_by_harness[(_norm_harness(session_row.get("harness")), sid_value)] = (
            decision
        )

    def _apply_session_decision(row: dict[str, Any]) -> bool:
        key = (_norm_harness(row.get("harness")), str(row.get("session_id") or ""))
        decision = session_decision_by_harness.get(key)
        if decision is None and not key[0]:
            decision = session_decision.get(key[1])
        if decision is None:
            return True
        allowed, best = decision
        if not allowed:
            return False
        explicit_values: list[Any] = repo_values_from_row(row)
        if (
            best
            and "/" in best
            and (not explicit_values or repo_values_overlap([best], explicit_values))
        ):
            row["repo_key"] = best
        return True

    lead_turns_all = [row for row in lead_turns_all if _apply_session_decision(row)]
    usage_all = [row for row in usage_all if _apply_session_decision(row)]
    lead_turns_all = _repo_filter_rows(lead_turns_all, include, exclude)
    usage_all = _repo_filter_rows(usage_all, include, exclude)
    hd_events = _repo_filter_rows(hd_events, include, exclude)
    hd_reviews = _repo_filter_rows(hd_reviews, include, exclude)
    retro_entries = _repo_filter_rows(retro_entries, include, exclude)

    kept_session_keys: set[tuple[str, str]] = set()
    for turn_row in lead_turns_all:
        kept_session_keys.add(
            (str(turn_row.get("harness") or ""), str(turn_row.get("session_id") or ""))
        )
    for usage_row in usage_all:
        kept_session_keys.add(
            (str(usage_row.get("harness") or ""), str(usage_row.get("session_id") or ""))
        )
    lead_sessions: list[dict[str, Any]] = []
    for session_row in rows_for(adapter_order, "lead_sessions"):
        candidate = dict(session_row)
        if (
            not repo_is_allowed(
                candidate.get("repo_key") or candidate.get("cwd") or "",
                include,
                exclude,
            )
            and (candidate.get("repo_key") or candidate.get("cwd"))
            and not _repo_filter_ok(candidate, include, exclude)
        ):
            continue
        if effective is not None:
            session_key = (
                str(candidate.get("harness") or ""),
                str(candidate.get("session_id") or ""),
            )
            started_moment = parse_ts(candidate.get("started_at"))
            ended_moment = parse_ts(candidate.get("ended_at"))
            has_dates = started_moment is not None or ended_moment is not None
            date_ok = (started_moment is not None and started_moment >= effective) or (
                ended_moment is not None and ended_moment >= effective
            )
            if has_dates and not date_ok and session_key not in kept_session_keys:
                continue
        lead_sessions.append(candidate)
    lead_sessions = _repo_filter_rows(lead_sessions, include, exclude)

    counts: dict[str, int] = {}
    cursor = format_ts(effective) if effective is not None else ""
    with store_obj.transaction():
        counts["lead_sessions"] = store_obj.upsert_lead_sessions(lead_sessions)
        counts["lead_turns"] = store_obj.upsert_lead_turns(lead_turns_all)
        counts["usage_entries"] = store_obj.upsert_usage_entries(usage_all)
        counts["hd_events"] = store_obj.upsert_hd_events(hd_events)
        counts["hd_reviews"] = store_obj.upsert_hd_reviews(hd_reviews)
        counts["retro_log_entries"] = store_obj.upsert_retro_log_entries(retro_entries)
        for name in ("hd", "pi", "agy", "codex", "opencode"):
            outcome_r = results.get(name, {})
            status = str(outcome_r.get("status") or "missing")
            if status not in ("ok", "missing", "offline"):
                status = "missing"
            store_obj.record_source(
                host,
                name,
                status,
                last_synced_at=synced_at,
                cursor=cursor,
                error=str(outcome_r.get("error") or ""),
            )
    sources_summary = {
        name: str(results.get(name, {}).get("status") or "missing")
        for name in ("hd", "pi", "agy", "codex", "opencode")
    }
    errors_summary = {
        name: str(value.get("error") or "") for name, value in results.items() if value.get("error")
    }
    overall = "ok" if all(v == "ok" for v in sources_summary.values()) else "partial"
    return SyncResult(
        {
            "status": overall,
            "host": host,
            "counts": counts,
            "sources": sources_summary,
            "errors": errors_summary,
            "since": format_ts(effective) if effective is not None else "",
            "lookback_since": format_ts(coerce_since(lookback_since))
            if lookback_since is not None
            else "",
        }
    )


def _now_iso() -> str:
    from .store import now_iso

    return now_iso()


def _retro_log_paths(cfg: Mapping[str, Any]) -> list[Path]:
    paths = cfg.get("paths") if isinstance(cfg.get("paths"), Mapping) else {}
    value = paths.get("retro_log") if isinstance(paths, Mapping) else None
    defaults = _default_retro_log_paths()
    if value is not None:
        if isinstance(value, (list, tuple)):
            return [Path(str(p)) for p in value]
        chosen = Path(str(value))
        if any(str(chosen) == str(d) for d in defaults):
            return defaults
        return [chosen]
    return defaults


_REPO_FILTER_KEYS = (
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


def _norm_harness(value: Any) -> str:
    text = str(value or "")
    return "pi" if text == "pi_rpc" else text


def _canonical_ref(
    table: str, row: Mapping[str, Any], host: str = ""
) -> tuple[str, str, dict[str, Any]]:
    normalized = normalize_row(table, row, host)
    sid = str(normalized.get("session_id") or "")
    return _norm_harness(normalized.get("harness")), sid, normalized


def _repo_filter_ok(row: Mapping[str, Any], include: list[str], exclude: list[str]) -> bool:
    values: list[Any] = []

    def collect(mapping: Mapping[str, Any], depth: int) -> None:
        for key in _REPO_FILTER_KEYS:
            if key in mapping and mapping[key] not in (None, ""):
                values.append(mapping[key])
        if depth <= 0:
            return
        for nested_key in ("raw", "raw_json"):
            nested = mapping.get(nested_key)
            if isinstance(nested, str) and nested.strip():
                try:
                    nested = _json_loads_strict(nested)
                except ValueError:
                    nested = None
            if isinstance(nested, Mapping):
                collect(nested, depth - 1)

    collect(row, 1)
    if not values:
        return repo_is_allowed("", include, exclude)
    expanded: list[str] = []
    for value in values:
        if isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str):
                    expanded.extend(repo_candidates(item))
                elif isinstance(item, Mapping):
                    for nested_key in (
                        "path",
                        "uri",
                        "url",
                        "cwd",
                        "repo_key",
                        "repository",
                        "repo",
                    ):
                        nested_value = item.get(nested_key)
                        if isinstance(nested_value, str) and nested_value:
                            expanded.extend(repo_candidates(nested_value))
        elif isinstance(value, Mapping):
            for nested_key in ("path", "uri", "url", "cwd", "repo_key", "repository", "repo"):
                nested_value = value.get(nested_key)
                if isinstance(nested_value, str) and nested_value:
                    expanded.extend(repo_candidates(nested_value))
        elif isinstance(value, str):
            expanded.extend(repo_candidates(value))
    if exclude and any(not schema.repo_allowed(c, None, exclude) for c in expanded):
        return False
    if include:
        return any(schema.repo_allowed(c, include, None) for c in expanded)
    return True


def _repo_filter_rows(
    rows: list[dict[str, Any]], include: list[str], exclude: list[str]
) -> list[dict[str, Any]]:
    if not include and not exclude:
        return rows
    return [row for row in rows if _repo_filter_ok(row, include, exclude)]


def _record_from_row(table: str, row: Mapping[str, Any], host: str) -> dict[str, Any]:
    record: dict[str, Any] = {"record_type": table, "host": host}
    for column, value in row.items():
        if column == "host":
            continue
        if column == "raw_json":
            parsed_raw: Any = value
            if isinstance(value, str) and value:
                try:
                    parsed_raw = _json_loads_strict(value)
                except ValueError:
                    parsed_raw = value
            record["raw"] = parsed_raw
            continue
        if isinstance(column, str) and column.endswith("_json"):
            parsed_val: Any = value
            if isinstance(value, str) and value:
                try:
                    parsed_val = _json_loads_strict(value)
                except ValueError:
                    parsed_val = value
            record[column] = parsed_val
            continue
        record[str(column)] = value
    return record


def _prepare_record(
    record: dict[str, Any], include: list[str], exclude: list[str]
) -> dict[str, Any] | None:
    if not _repo_filter_ok(record, include, exclude):
        return None
    prepared_any = _transform_json_string_fields(dict(record), strict=False)
    redacted_any = schema.redact_obj(prepared_any)
    if not isinstance(redacted_any, dict):
        return None
    bounded_any = bound_excerpt_obj(redacted_any)
    if not isinstance(bounded_any, dict):
        return None
    redacted: dict[str, Any] = {str(k): v for k, v in bounded_any.items()}
    for key in ("excerpt", "text", "title", "subject", "error"):
        val = redacted.get(key)
        if isinstance(val, str):
            redacted[key] = schema.bound_excerpt(val)
    if not _repo_filter_ok(redacted, include, exclude):
        return None
    return redacted


def _preserve_original_alias(record: dict[str, Any], original: str) -> None:
    if not original or "/" in original or "\\" in original:
        return
    raw = record.get("raw")
    if isinstance(raw, dict) and "repo_key" not in raw:
        record["raw"] = {**raw, "repo_key": original}


def _normalize_exported_repo_key(
    record: dict[str, Any], path_values: Iterable[Any], cache: dict[str, str]
) -> str:
    original = str(record.get("repo_key") or "")
    stored = schema.normalize_repo_key(original)
    if "/" in stored:
        record["repo_key"] = stored
        return stored
    for candidate in path_values:
        if isinstance(candidate, str):
            canonical = git_gh.canonical_repo_key_for_path(candidate, cache=cache)
            if canonical:
                record["repo_key"] = canonical
                _preserve_original_alias(record, original)
                return canonical
    return ""


def _excluded_by_original(record: Mapping[str, Any], exclude: list[str]) -> bool:
    return bool(exclude) and not _repo_filter_ok(record, [], exclude)


def export_bundle(*args: Any, **kwargs: Any) -> ExportResult:
    store_arg: Any = kwargs.pop("store", None)
    cfg_arg: Any = kwargs.pop("config", None)
    if cfg_arg is None:
        cfg_arg = kwargs.pop("cfg", None)
    since_arg: Any = kwargs.pop("since", None)
    host_arg: Any = kwargs.pop("host", None)
    lookback_arg: Any = kwargs.pop("lookback_since", None)
    stream: Any = kwargs.pop("stream", None)
    if stream is None:
        for key in ("out", "output", "fileobj", "sink", "writer"):
            if key in kwargs:
                stream = kwargs.pop(key)
                break
    positional_after: list[Any] = []
    for item in args:
        if isinstance(item, RetroStore):
            if store_arg is None:
                store_arg = item
            continue
        if isinstance(item, sqlite3.Connection):
            if store_arg is None:
                store_arg = item
            continue
        if isinstance(item, Mapping):
            if cfg_arg is None:
                cfg_arg = item
            elif store_arg is None and _looks_like_db_mapping(item):
                store_arg = item
            continue
        if hasattr(item, "write") and callable(item.write):
            if stream is None:
                stream = item
            continue
        if isinstance(item, (datetime, date)):
            positional_after.append(item)
            continue
        if isinstance(item, (str, Path)):
            text = str(item)
            if text.endswith(".db") and store_arg is None and cfg_arg is not None:
                store_arg = item
                continue
            positional_after.append(item)
            continue
        positional_after.append(item)
    for item in positional_after:
        if since_arg is None and isinstance(item, (str, datetime, date, int, float)):
            since_arg = item
        elif host_arg is None and isinstance(item, str):
            host_arg = item
        elif lookback_arg is None:
            lookback_arg = item

    cfg = normalize_config(
        cfg_arg,
        **{k: v for k, v in kwargs.items() if k in ("include_repos", "exclude_repos", "host")},
    )
    include: list[str] = list(cfg.get("include_repos") or [])
    exclude: list[str] = list(cfg.get("exclude_repos") or [])
    host = str(host_arg or cfg.get("host") or default_host())
    effective = _effective_since(since_arg, lookback_arg)
    lookback_dt = coerce_since(lookback_arg) if lookback_arg is not None else None
    store_obj = _as_store(store_arg, cfg)

    records: list[dict[str, Any]] = []

    def fetch(table: str, order: str) -> list[dict[str, Any]]:
        from .store import TABLE_COLUMNS

        columns = TABLE_COLUMNS[table]
        rows = store_obj.conn.execute(
            f"SELECT {', '.join(columns)} FROM {table} WHERE host=? ORDER BY {order}",
            (host,),
        ).fetchall()
        return [dict(zip(columns, row)) for row in rows]

    canonical_cache: dict[str, str] = {}
    hd_event_rows = fetch("hd_events", "ts, event_id")
    kept_hd_events: list[dict[str, Any]] = []
    for row in hd_event_rows:
        if effective is not None:
            moment = parse_ts(row.get("ts"))
            if moment is not None and moment < effective:
                continue
        record = _record_from_row("hd_events", row, host)
        if _excluded_by_original(record, exclude):
            continue
        _normalize_exported_repo_key(record, (record.get("repo_root"),), canonical_cache)
        prepared = _prepare_record(record, include, exclude)
        if prepared is not None:
            kept_hd_events.append(prepared)
    records.extend(kept_hd_events)

    review_rows = fetch("hd_reviews", "review_key")
    for row in review_rows:
        prepared = _prepare_record(_record_from_row("hd_reviews", row, host), include, exclude)
        if prepared is not None:
            records.append(prepared)

    retro_rows = fetch("retro_log_entries", "ts, entry_key")
    for row in retro_rows:
        if lookback_dt is not None:
            moment = parse_ts(row.get("ts") or row.get("date"))
            if moment is not None and moment < lookback_dt:
                continue
        prepared = _prepare_record(
            _record_from_row("retro_log_entries", row, host), include, exclude
        )
        if prepared is not None:
            records.append(prepared)

    session_rows = fetch("lead_sessions", "started_at, session_id")
    export_session_decision: dict[str, tuple[bool, str]] = {}
    export_session_decision_by_harness: dict[tuple[str, str], tuple[bool, str]] = {}
    for session_row in session_rows:
        sid_value = str(session_row.get("session_id") or "")
        if not sid_value:
            continue
        enriched_session = _record_from_row("lead_sessions", session_row, host)
        session_repo_key = _normalize_exported_repo_key(
            enriched_session,
            (enriched_session.get("cwd"), enriched_session.get("project")),
            canonical_cache,
        )
        decision = (
            _repo_filter_ok(enriched_session, include, exclude)
            and not _excluded_by_original(session_row, exclude),
            session_repo_key or best_repo_key_from_row(enriched_session),
        )
        export_session_decision[sid_value] = decision
        export_session_decision_by_harness[
            (_norm_harness(session_row.get("harness")), sid_value)
        ] = decision

    def _export_child_record(table: str, row: dict[str, Any]) -> dict[str, Any] | None:
        if _excluded_by_original(row, exclude):
            return None
        key = (_norm_harness(row.get("harness")), str(row.get("session_id") or ""))
        decision = export_session_decision_by_harness.get(key)
        if decision is None and not key[0]:
            decision = export_session_decision.get(key[1])
        enriched = dict(row)
        if decision is not None:
            allowed, best = decision
            if not allowed:
                return None
            explicit_values = repo_values_from_row(enriched)
            if (
                best
                and "/" in best
                and (not explicit_values or repo_values_overlap([best], explicit_values))
            ):
                enriched["repo_key"] = best
        return _prepare_record(_record_from_row(table, enriched, host), include, exclude)

    turn_rows = fetch("lead_turns", "ts, session_id, turn_id")
    kept_turns: list[dict[str, Any]] = []
    for row in turn_rows:
        if effective is not None:
            moment = parse_ts(row.get("ts"))
            if moment is not None and moment < effective:
                continue
        prepared = _export_child_record("lead_turns", row)
        if prepared is not None:
            kept_turns.append(prepared)

    usage_rows = fetch("usage_entries", "ts, session_id, entry_id")
    kept_usages: list[dict[str, Any]] = []
    for row in usage_rows:
        if effective is not None:
            moment = parse_ts(row.get("ts"))
            if moment is not None and moment < effective:
                continue
        prepared = _export_child_record("usage_entries", row)
        if prepared is not None:
            kept_usages.append(prepared)

    kept_session_keys: set[tuple[str, str]] = set()
    for rec in kept_turns:
        kept_session_keys.add((str(rec.get("harness") or ""), str(rec.get("session_id") or "")))
    for rec in kept_usages:
        kept_session_keys.add((str(rec.get("harness") or ""), str(rec.get("session_id") or "")))

    kept_sessions: list[dict[str, Any]] = []
    for row in session_rows:
        if effective is not None:
            session_key = (str(row.get("harness") or ""), str(row.get("session_id") or ""))
            started_m = parse_ts(row.get("started_at"))
            ended_m = parse_ts(row.get("ended_at"))
            has_dates = started_m is not None or ended_m is not None
            date_ok = (started_m is not None and started_m >= effective) or (
                ended_m is not None and ended_m >= effective
            )
            if has_dates and not date_ok and session_key not in kept_session_keys:
                continue
        session_record = _record_from_row("lead_sessions", row, host)
        if _excluded_by_original(session_record, exclude):
            continue
        _normalize_exported_repo_key(
            session_record,
            (session_record.get("cwd"), session_record.get("project")),
            canonical_cache,
        )
        prepared = _prepare_record(session_record, include, exclude)
        if prepared is not None:
            kept_sessions.append(prepared)

    records.extend(kept_sessions)
    records.extend(kept_turns)
    records.extend(kept_usages)

    trailer: dict[str, Any] = {
        "record_type": "bundle_end",
        "host": host,
        "record_count": len(records),
    }
    trailer_redacted_any = schema.redact_obj(trailer)
    if isinstance(trailer_redacted_any, dict):
        trailer = {str(k): v for k, v in trailer_redacted_any.items()}
    emitted = list(records) + [trailer]
    lines = [
        json.dumps(item, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        for item in emitted
    ]
    if stream is None:
        target: TextIO = sys.stdout
        for line in lines:
            target.write(line + "\n")
    elif isinstance(stream, (str, Path)):
        Path(stream).write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    elif hasattr(stream, "write") and callable(stream.write):
        for line in lines:
            stream.write(line + "\n")
    elif callable(stream):
        for line in lines:
            stream(line)
    else:
        for line in lines:
            sys.stdout.write(line + "\n")
    return ExportResult(emitted, len(records))


def _looks_like_db_mapping(value: Mapping[str, Any]) -> bool:
    return any(k in value for k in ("db_path", "database", "conn", "connection"))


def _decode(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _normalize_runner_result(result: Any) -> tuple[int, str, str]:
    if result is None:
        return 0, "", ""
    if isinstance(result, (str, bytes)):
        return 0, _decode(result), ""
    if isinstance(result, Mapping):
        rc_raw = None
        for key in ("returncode", "return_code", "rc", "exit_code", "code", "status_code"):
            if key in result:
                rc_raw = result[key]
                break
        if isinstance(rc_raw, int) and not isinstance(rc_raw, bool):
            rc = rc_raw
        elif isinstance(rc_raw, str) and rc_raw.lstrip("-").isdigit():
            rc = int(rc_raw)
        else:
            rc = 0
        stdout_val = ""
        for key in ("stdout", "out", "output", "data", "result"):
            if key in result:
                stdout_val = _decode(result[key])
                break
        stderr_val = ""
        for key in ("stderr", "err", "error"):
            if key in result:
                stderr_val = _decode(result[key])
                break
        return rc, stdout_val, stderr_val
    if isinstance(result, (tuple, list)):
        if len(result) == 3:
            first, second, third = result
            if isinstance(first, int) and not isinstance(first, bool):
                return first, _decode(second), _decode(third)
            if isinstance(third, int) and not isinstance(third, bool):
                return third, _decode(first), _decode(second)
        if len(result) == 2:
            return 0, _decode(result[0]), _decode(result[1])
        if len(result) == 1:
            return 0, _decode(result[0]), ""
        return 0, "", ""
    rc_attr = getattr(result, "returncode", None)
    if rc_attr is None:
        rc_attr = getattr(result, "exit_code", 0)
    try:
        rc_int = int(rc_attr) if rc_attr is not None else 0
    except (TypeError, ValueError):
        rc_int = 0
    return rc_int, _decode(getattr(result, "stdout", "")), _decode(getattr(result, "stderr", ""))


def _call_runner(runner: Any, cmd: list[str], timeout: float) -> Any:
    if runner is None:
        completed = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return completed
    target = runner
    if not callable(target) and hasattr(target, "run"):
        target = target.run
    if not callable(target):
        raise TypeError("runner is not callable")
    try:
        signature = inspect.signature(target)
    except (TypeError, ValueError):
        return target(cmd, timeout=timeout)
    params = list(signature.parameters.values())
    has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
    positional = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    if has_var_kw or any(p.name == "timeout" for p in params):
        return target(cmd, timeout=timeout)
    if len(positional) >= 2:
        return target(cmd, timeout)
    return target(cmd)


_TABLE_ALIASES: dict[str, str] = {
    "hd_event": "hd_events",
    "hd_events": "hd_events",
    "event": "hd_events",
    "events": "hd_events",
    "hd_review": "hd_reviews",
    "hd_reviews": "hd_reviews",
    "review": "hd_reviews",
    "reviews": "hd_reviews",
    "retro_log_entry": "retro_log_entries",
    "retro_log_entries": "retro_log_entries",
    "retro_log": "retro_log_entries",
    "retro_entry": "retro_log_entries",
    "lead_session": "lead_sessions",
    "lead_sessions": "lead_sessions",
    "session": "lead_sessions",
    "sessions": "lead_sessions",
    "lead_turn": "lead_turns",
    "lead_turns": "lead_turns",
    "turn": "lead_turns",
    "turns": "lead_turns",
    "usage_entry": "usage_entries",
    "usage_entries": "usage_entries",
    "usage": "usage_entries",
    "repo_checkout": "repo_checkouts",
    "repo_checkouts": "repo_checkouts",
    "checkout": "repo_checkouts",
    "checkouts": "repo_checkouts",
    "git_commit": "git_commits",
    "git_commits": "git_commits",
    "commit": "git_commits",
    "commits": "git_commits",
    "gh_pr": "gh_prs",
    "gh_prs": "gh_prs",
    "pr": "gh_prs",
    "prs": "gh_prs",
    "pull_request": "gh_prs",
    "gh_issue": "gh_issues",
    "gh_issues": "gh_issues",
    "issue": "gh_issues",
    "issues": "gh_issues",
    "retro_run": "retro_runs",
    "retro_runs": "retro_runs",
    "run": "retro_runs",
    "runs": "retro_runs",
    "source": "sources",
    "sources": "sources",
}

_ALLOWED_USAGE_SOURCES = {"hd_journal", "hd_pi_session", "pi_session", "agy", "codex", "opencode"}
_USAGE_SOURCE_ALIASES: dict[str, str] = {
    "hd": "hd_journal",
    "hd_journal": "hd_journal",
    "hd_pi": "hd_pi_session",
    "hd_pi_session": "hd_pi_session",
    "pi": "pi_session",
    "pi_session": "pi_session",
    "agy": "agy",
    "codex": "codex",
    "opencode": "opencode",
}


def _record_table(record: Mapping[str, Any]) -> str | None:
    raw = ""
    for key in ("record_type", "recordType", "type", "table", "kind_table"):
        value = record.get(key)
        if isinstance(value, str) and value:
            raw = value
            break
    if not raw:
        return None
    normalized = raw.strip().lower()
    if normalized == "bundle_end":
        return None
    return _TABLE_ALIASES.get(normalized)


def _record_row(record: Mapping[str, Any], table: str, host: str) -> dict[str, Any]:
    payload: dict[str, Any] = {}
    for key in ("data", "fields", "row", "record", "payload", "value"):
        nested = record.get(key)
        if isinstance(nested, Mapping):
            for nested_key, nested_val in nested.items():
                payload[str(nested_key)] = nested_val
    for key, value in record.items():
        if key in ("record_type", "recordType", "type", "table"):
            continue
        payload[str(key)] = value
    if isinstance(payload.get("raw"), Mapping):
        raw_copy = {str(k): v for k, v in payload["raw"].items()}
        if "host" in raw_copy:
            raw_copy["host"] = host
        payload["raw"] = raw_copy
        payload.setdefault("raw_json", raw_copy)
    payload["host"] = host
    if table == "usage_entries":
        source_raw = payload.get("source")
        if isinstance(source_raw, str):
            payload["source"] = _USAGE_SOURCE_ALIASES.get(source_raw, source_raw)
        if payload.get("source") not in _ALLOWED_USAGE_SOURCES:
            payload["source"] = "pi_session"
    if table == "retro_log_entries" and not payload.get("ts"):
        payload["ts"] = payload.get("date") or ""
    return payload


def sync_remote(
    store: Any = None,
    remote: Any = None,
    since: Any = None,
    lookback_since: Any = None,
    config: Any = None,
    runner: Any = None,
    **kwargs: Any,
) -> SyncResult:
    if callable(lookback_since) or hasattr(lookback_since, "run"):
        if runner is None:
            runner = lookback_since
        lookback_since = None
    if callable(config) or hasattr(config, "run"):
        if runner is None:
            runner = config
        config = None
    if "runner" in kwargs and runner is None:
        runner = kwargs.pop("runner")
    for key in ("cmd_runner", "run", "transport", "executor"):
        if key in kwargs and runner is None:
            runner = kwargs.pop(key)
    if "since" in kwargs and since is None:
        since = kwargs.pop("since")
    if "lookback_since" in kwargs and lookback_since is None:
        lookback_since = kwargs.pop("lookback_since")
    if "config" in kwargs and config is None:
        config = kwargs.pop("config")
    if "cfg" in kwargs and config is None:
        config = kwargs.pop("cfg")
    explicit_timeout = kwargs.pop("timeout", None)
    remote_timeout_kwarg = kwargs.pop("remote_timeout", None)

    cfg = normalize_config(
        config, **{k: v for k, v in kwargs.items() if k in ("include_repos", "exclude_repos")}
    )
    if remote_timeout_kwarg is not None:
        cfg["remote_timeout"] = remote_timeout_kwarg
    include: list[str] = list(cfg.get("include_repos") or [])
    exclude: list[str] = list(cfg.get("exclude_repos") or [])

    resolved_remote: dict[str, Any] | None = None
    if isinstance(remote, Mapping) or hasattr(remote, "name") or hasattr(remote, "ssh"):
        resolved_remote = _normalize_remote(remote)
    elif isinstance(remote, str):
        for candidate in cfg.get("remotes") or []:
            normalized_c = _normalize_remote(candidate)
            if normalized_c.get("name") == remote or normalized_c.get("ssh") == remote:
                resolved_remote = normalized_c
                break
        if resolved_remote is None:
            resolved_remote = {"name": remote, "ssh": remote, "collector_cmd": ""}
    elif remote is None:
        remotes_list = cfg.get("remotes") or []
        if remotes_list:
            resolved_remote = _normalize_remote(remotes_list[0])
    if resolved_remote is None:
        resolved_remote = {"name": "remote", "ssh": "", "collector_cmd": ""}
    timeout_candidate: Any = explicit_timeout
    if timeout_candidate is None:
        timeout_candidate = resolved_remote.get("timeout")
    if timeout_candidate is None:
        timeout_candidate = cfg.get("remote_timeout")
    timeout_value = _positive_timeout(timeout_candidate)
    if timeout_value is None:
        timeout_value = 300.0
    remote_name = str(resolved_remote.get("name") or resolved_remote.get("ssh") or "remote")
    ssh_target = str(resolved_remote.get("ssh") or "")
    collector_cmd = str(resolved_remote.get("collector_cmd") or "")

    store_obj = _as_store(store, cfg)
    effective = _effective_since(since, lookback_since)
    effective_iso = format_ts(effective) if effective is not None else ""

    def fail(message: str) -> SyncResult:
        safe = schema.bound_excerpt(schema.redact_text(message))
        with contextlib.suppress(Exception):
            store_obj.record_source(
                remote_name,
                "remote_ssh",
                "offline",
                error=safe,
                preserve_times=True,
            )
        return SyncResult(
            {
                "status": "offline",
                "host": remote_name,
                "error": safe,
                "warning": safe,
                "record_count": 0,
                "counts": {},
            }
        )

    if not ssh_target or not collector_cmd:
        return fail("remote ssh target or collector command missing")

    cmd: list[str] = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        ssh_target,
    ]
    try:
        collector_parts = shlex.split(collector_cmd)
    except ValueError:
        collector_parts = collector_cmd.split()
    cmd.extend(collector_parts)
    cmd.append("export")
    cmd.append("--since")
    cmd.append(effective_iso)
    for repo in include:
        cmd.append("--include-repo")
        cmd.append(repo)
    for repo in exclude:
        cmd.append("--exclude-repo")
        cmd.append(repo)

    try:
        raw_result = _call_runner(runner, cmd, timeout_value)
    except subprocess.TimeoutExpired:
        return fail("ssh timed out")
    except TimeoutError:
        return fail("ssh timed out")
    except Exception:  # noqa: BLE001 - any runner failure is an offline warning
        return fail("ssh runner failed")

    returncode, stdout_text, _stderr_text = _normalize_runner_result(raw_result)
    if returncode != 0:
        return fail(f"ssh exited {returncode}")

    lines = [line for line in stdout_text.split("\n") if line.strip()]
    if not lines:
        return fail("bundle_end trailer missing")
    parsed_records: list[dict[str, Any]] = []
    for index, line in enumerate(lines, 1):
        try:
            parsed_any: Any = _json_loads_strict(line)
        except (ValueError, OverflowError):
            return fail(f"corrupt bundle at line {index}")
        if not isinstance(parsed_any, dict):
            return fail(f"corrupt bundle at line {index}")
        parsed_records.append({str(k): v for k, v in parsed_any.items()})
    trailer = parsed_records[-1]
    trailer_type = str(trailer.get("record_type") or trailer.get("type") or "")
    if trailer_type != "bundle_end":
        return fail("bundle_end trailer missing")
    declared_raw = trailer.get("record_count")
    declared: int | None = None
    if isinstance(declared_raw, int) and not isinstance(declared_raw, bool):
        declared = declared_raw
    actual = len(parsed_records) - 1
    if declared is None or declared != actual:
        shown = declared if declared is not None else "missing"
        return fail(f"bundle_end record_count mismatch trailer={shown} actual={actual}")
    data_records = parsed_records[:-1]
    for record_mid in data_records:
        mid_type = str(record_mid.get("record_type") or record_mid.get("type") or "")
        if mid_type == "bundle_end":
            return fail("bundle_end trailer missing")

    allowed_remote_tables = {
        "hd_events",
        "hd_reviews",
        "retro_log_entries",
        "lead_sessions",
        "lead_turns",
        "usage_entries",
    }
    remote_session_decision: dict[str, tuple[bool, str]] = {}
    remote_session_decision_by_harness: dict[tuple[str, str], tuple[bool, str]] = {}
    try:
        for record_in in data_records:
            table_name = _record_table(record_in)
            if table_name is None or table_name not in allowed_remote_tables:
                return fail("remote bundle invalid record type")
            if table_name != "lead_sessions":
                continue
            converted_session = _record_row(record_in, table_name, remote_name)
            parsed_session_any: Any = _transform_json_string_fields(
                dict(converted_session), strict=False
            )
            parsed_session = (
                {str(k): v for k, v in parsed_session_any.items()}
                if isinstance(parsed_session_any, dict)
                else converted_session
            )
            parsed_record_any: Any = _transform_json_string_fields(dict(record_in), strict=False)
            parsed_record = (
                {str(k): v for k, v in parsed_record_any.items()}
                if isinstance(parsed_record_any, dict)
                else dict(record_in)
            )
            _, _, normalized_session = _canonical_ref(table_name, parsed_session, remote_name)
            session_allowed = (
                _repo_filter_ok(parsed_session, include, exclude)
                and _repo_filter_ok(parsed_record, include, exclude)
                and _repo_filter_ok(normalized_session, include, exclude)
            )
            merged_session: dict[str, Any] = dict(parsed_record)
            merged_session.update(parsed_session)
            session_best = best_repo_key_from_row(merged_session)
            sid_value = str(normalized_session.get("session_id") or "")
            if sid_value:
                decision = (session_allowed, session_best)
                remote_session_decision[sid_value] = decision
                remote_session_decision_by_harness[
                    (_norm_harness(normalized_session.get("harness")), sid_value)
                ] = decision
    except Exception:  # noqa: BLE001 - malformed payload must abort before writes
        return fail("remote bundle conversion failed")

    grouped: dict[str, list[dict[str, Any]]] = {}
    try:
        for record_in in data_records:
            table_name = _record_table(record_in)
            if table_name is None or table_name not in allowed_remote_tables:
                return fail("remote bundle invalid record type")
            converted = _record_row(record_in, table_name, remote_name)
            parsed_converted_any: Any = _transform_json_string_fields(converted, strict=True)
            if not isinstance(parsed_converted_any, dict):
                return fail("remote bundle conversion failed")
            converted = {str(k): v for k, v in parsed_converted_any.items()}
            parsed_record_any = _transform_json_string_fields(record_in, strict=False)
            parsed_record = (
                {str(k): v for k, v in parsed_record_any.items()}
                if isinstance(parsed_record_any, dict)
                else dict(record_in)
            )
            if not _repo_filter_ok(converted, include, exclude):
                continue
            if not _repo_filter_ok(parsed_record, include, exclude):
                continue
            if table_name in ("lead_turns", "usage_entries"):
                child_harness, child_session_id, normalized_child = _canonical_ref(
                    table_name, converted, remote_name
                )
                child_key = (child_harness, child_session_id)
                child_decision = remote_session_decision_by_harness.get(child_key)
                if child_decision is None and not child_harness:
                    child_decision = remote_session_decision.get(child_session_id)
                if child_decision is not None:
                    child_allowed, child_best = child_decision
                    if not child_allowed:
                        continue
                    explicit_values = repo_values_from_row(converted)
                    if normalized_child.get("repo_key"):
                        explicit_values.append(normalized_child["repo_key"])
                    if (
                        child_best
                        and "/" in child_best
                        and (
                            not explicit_values
                            or repo_values_overlap([child_best], explicit_values)
                        )
                    ):
                        converted["repo_key"] = child_best
            redacted_any = schema.redact_obj(converted)
            if isinstance(redacted_any, dict):
                converted = {str(k): v for k, v in redacted_any.items()}
            bounded_any = bound_excerpt_obj(converted)
            if isinstance(bounded_any, dict):
                converted = {str(k): v for k, v in bounded_any.items()}
            if not _repo_filter_ok(converted, include, exclude):
                continue
            converted["host"] = remote_name
            normalized_row = normalize_row(table_name, converted, remote_name)
            for pk_column in PRIMARY_KEYS[table_name]:
                if pk_column == "host":
                    continue
                pk_value = normalized_row.get(pk_column)
                if not isinstance(pk_value, str) or pk_value == "":
                    return fail("remote bundle invalid record")
            grouped.setdefault(table_name, []).append(converted)
    except Exception:  # noqa: BLE001 - malformed payload must abort before writes
        return fail("remote bundle conversion failed")

    upsert_methods: dict[str, Any] = {
        "hd_events": store_obj.upsert_hd_events,
        "hd_reviews": store_obj.upsert_hd_reviews,
        "retro_log_entries": store_obj.upsert_retro_log_entries,
        "lead_sessions": store_obj.upsert_lead_sessions,
        "lead_turns": store_obj.upsert_lead_turns,
        "usage_entries": store_obj.upsert_usage_entries,
    }
    order_tables = [
        "hd_events",
        "hd_reviews",
        "retro_log_entries",
        "lead_sessions",
        "lead_turns",
        "usage_entries",
    ]
    counts: dict[str, int] = {}
    cursor = effective_iso
    if not cursor:
        max_moment: datetime | None = None
        for record_in in data_records:
            moment_c = parse_ts(
                record_in.get("ts") or record_in.get("timestamp") or record_in.get("date")
            )
            if moment_c is not None and (max_moment is None or moment_c > max_moment):
                max_moment = moment_c
        cursor = format_ts(max_moment) if max_moment is not None else ""
    synced_at = _now_iso()
    try:
        with store_obj.transaction():
            for table_name in order_tables:
                rows_in = grouped.get(table_name)
                if rows_in:
                    method = upsert_methods[table_name]
                    counts[table_name] = int(method(rows_in))
            store_obj.record_source(
                remote_name,
                "remote_ssh",
                "ok",
                last_synced_at=synced_at,
                cursor=cursor,
                error="",
            )
    except Exception:  # noqa: BLE001 - transaction rolled back; record offline separately
        return fail("remote sync transaction failed")
    return SyncResult(
        {
            "status": "ok",
            "host": remote_name,
            "error": "",
            "warning": "",
            "record_count": actual,
            "counts": counts,
            "cursor": cursor,
            "last_synced_at": synced_at,
        }
    )
