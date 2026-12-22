from __future__ import annotations

import copy
import json
import math
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import git_gh, schema
from .store import format_ts, parse_ts

_PACKED_CATEGORIES = (
    "tasks",
    "implicit_rework_candidates",
    "notes",
    "friction",
    "anomalies",
    "human_turn_excerpts",
)
_PHASE1_MAX_EXCERPTS = 25
_PHASE1_MAX_ANOMALIES = 20
_PHASE1_MIN_CLEAN_TASKS = 5
_RELATIVE_WINDOW = re.compile(r"(\d+)([dhms])")
_OUTCOMES = (
    "ok",
    "fail",
    "decide",
    "stopped",
    "cancelled",
    "worker_exited",
    "provider_error",
    "unknown_legacy",
)
_AUTONOMY_DENOMINATOR = ("ok", "fail", "decide", "stopped", "cancelled", "worker_exited")
_GATES = ("check_s", "scope_s", "claims_s", "red_s")
_CAUSES = ("check", "scope", "claims", "red")

_COLUMNS: dict[str, tuple[str, ...]] = {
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
    "repo_checkouts": (
        "repo_key",
        "repo_path",
        "updated_at",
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
}

_TABLES = tuple(_COLUMNS.keys())


def _conn_of(store: Any) -> sqlite3.Connection:
    if isinstance(store, sqlite3.Connection):
        return store
    conn = getattr(store, "conn", None)
    if isinstance(conn, sqlite3.Connection):
        return conn
    raise TypeError("store must be a RetroStore or sqlite3.Connection")


def _fetch(conn: sqlite3.Connection, table: str) -> list[dict[str, Any]]:
    columns = _COLUMNS[table]
    try:
        rows = conn.execute(f"SELECT {', '.join(columns)} FROM {table}").fetchall()
    except sqlite3.Error:
        return []
    result: list[dict[str, Any]] = []
    for row in rows:
        result.append(dict(zip(columns, row)))
    return result


def _all_tables(conn: sqlite3.Connection) -> dict[str, list[dict[str, Any]]]:
    return {table: _fetch(conn, table) for table in _TABLES}


def _resolve_window(since: Any, until: Any, as_of: Any) -> tuple[datetime, datetime, datetime]:
    until_dt = parse_ts(until) or parse_ts(as_of) or datetime.now(timezone.utc)
    as_of_dt = parse_ts(as_of) or until_dt
    since_dt: datetime | None = None
    if isinstance(since, str):
        match = _RELATIVE_WINDOW.fullmatch(since.strip())
        if match is not None:
            amount = int(match.group(1))
            seconds = amount * {"d": 86400, "h": 3600, "m": 60, "s": 1}[match.group(2)]
            since_dt = until_dt - timedelta(seconds=seconds)
    if since_dt is None:
        since_dt = parse_ts(since)
    if since_dt is None:
        since_dt = until_dt - timedelta(days=7)
    return since_dt, until_dt, as_of_dt


def _in_window(value: Any, since_dt: datetime, until_dt: datetime) -> bool:
    moment = parse_ts(value)
    return moment is not None and since_dt <= moment < until_dt


def _loads(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if not isinstance(value, str) or not value.strip():
        return default
    try:
        parsed: Any = json.loads(value)
    except ValueError:
        return default
    return parsed


def _as_int(value: Any) -> int:
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip())) if value.strip() else 0
        except ValueError:
            return 0
    return 0


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value.strip():
        try:
            return float(value.strip())
        except ValueError:
            return None
    return None


def _pct(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    return 100.0 * numerator / denominator


def _rate(numerator: float, denominator: float) -> float | None:
    if denominator <= 0:
        return None
    return numerator / denominator


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = int(math.ceil(0.9 * len(ordered))) - 1
    index = max(0, min(index, len(ordered) - 1))
    return float(ordered[index])


def _timing_stats(values: list[float]) -> dict[str, Any]:
    total = float(sum(values)) if values else 0.0
    return {
        "count": len(values),
        "total_s": total,
        "mean_s": (total / len(values)) if values else None,
        "median_s": _median(values),
        "p90_s": _p90(values),
    }


def _count_stats(values: Sequence[int | float]) -> dict[str, Any]:
    numeric = [float(value) for value in values]
    total: int | float = sum(values) if values else 0
    return {
        "count": len(values),
        "total": total,
        "mean": (float(total) / len(values)) if values else None,
        "median": _median(numeric),
        "p90": _p90(numeric),
    }


def _loop_repo_key(row: dict[str, Any]) -> str:
    repo_key = row.get("repo_key")
    return (
        schema.normalize_repo_key(str(repo_key or ""))
        or str(repo_key or "").strip()
        or str(row.get("repo_root") or "").strip()
    )


def _sorted_counts(counter: Counter[str]) -> dict[str, int]:
    return {key: counter[key] for key in sorted(counter)}


def _raw_of(row: dict[str, Any]) -> dict[str, Any]:
    parsed = _loads(row.get("raw_json"), {})
    if isinstance(parsed, dict):
        return {str(k): v for k, v in parsed.items()}
    return {}


def _text_of(row: dict[str, Any], raw: dict[str, Any], *keys: str) -> str:
    for key in keys:
        value = row.get(key)
        if isinstance(value, str) and value:
            return value
        value = raw.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "y")
    return bool(value)


def _outcome_of(row: dict[str, Any], raw: dict[str, Any]) -> str:
    final = _text_of(row, raw, "final_outcome", "outcome").strip().lower()
    if final:
        normalized = _normalize_outcome(final)
        if normalized is not None:
            return normalized
        return "unknown_legacy" if final not in _OUTCOMES else final
    status = _text_of(row, raw, "status").strip().lower()
    if "provider_error" in status or "provider error" in status:
        return "provider_error"
    if "stopped" in status:
        return "stopped"
    if "cancelled" in status or "canceled" in status:
        return "cancelled"
    if "worker_exited" in status or "worker exited" in status:
        return "worker_exited"
    check_exit = raw.get("check_exit", raw.get("check-exit"))
    if check_exit is not None and str(check_exit).strip() not in ("", "0"):
        return "fail"
    outside = raw.get("outside_scope", raw.get("outside"))
    if isinstance(outside, list) and outside:
        return "fail"
    if isinstance(outside, str) and outside.strip():
        return "fail"
    red_exit = raw.get("red_exit", raw.get("red-exit"))
    if red_exit is not None and str(red_exit).strip() == "0":
        return "fail"
    claims = raw.get("claims")
    if (
        isinstance(claims, dict)
        and (_as_int(claims.get("bad")) > 0 or _as_int(claims.get("found")) > 0)
        and _truthy(claims.get("autofix", True))
    ):
        return "fail"
    if "needs_decision" in status or "needs decision" in status:
        return "decide"
    if "invalid" in status or "inconclusive" in status or "failed" in status:
        return "fail"
    if "done" in status:
        if check_exit is not None and str(check_exit).strip() == "0":
            return "ok"
        return "unknown_legacy"
    return "unknown_legacy"


def _normalize_outcome(value: str) -> str | None:
    lowered = value.strip().lower().replace(" ", "_").replace("-", "_")
    aliases: dict[str, str] = {
        "success": "ok",
        "succeeded": "ok",
        "pass": "ok",
        "passed": "ok",
        "done": "ok",
        "failure": "fail",
        "failed": "fail",
        "error": "fail",
        "needs_decision": "decide",
        "need_decision": "decide",
        "decision": "decide",
        "canceled": "cancelled",
        "cancel": "cancelled",
        "worker_exit": "worker_exited",
        "exited": "worker_exited",
        "provider_errors": "provider_error",
    }
    if lowered in aliases:
        return aliases[lowered]
    if lowered in _OUTCOMES:
        return lowered
    if "provider_error" in lowered:
        return "provider_error"
    if "worker_exited" in lowered:
        return "worker_exited"
    if "cancelled" in lowered or "canceled" in lowered:
        return "cancelled"
    if "stopped" in lowered:
        return "stopped"
    if "decide" in lowered or "decision" in lowered:
        return "decide"
    if lowered == "fail" or "failed" in lowered:
        return "fail"
    if lowered == "ok":
        return "ok"
    return None


def _collect_session_ids(value: Any, found: set[str], depth: int = 0) -> None:
    if depth > 4:
        return
    if isinstance(value, dict):
        for key, item in value.items():
            lowered = str(key).lower()
            if lowered in (
                "session_id",
                "sessionid",
                "session_uuid",
                "sessionuuid",
                "session",
            ):
                if isinstance(item, str) and item.strip():
                    found.add(item.strip())
            elif lowered == "session_file":
                if isinstance(item, str) and item.strip():
                    stem = Path(item).stem
                    if stem and stem != item:
                        found.add(stem)
                    found.add(item.strip())
            else:
                _collect_session_ids(item, found, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _collect_session_ids(item, found, depth + 1)


def _has_final_outcome(row: dict[str, Any], raw: dict[str, Any]) -> bool:
    return bool(_text_of(row, raw, "final_outcome", "outcome").strip())


def _ask_linkage(row: dict[str, Any], raw: dict[str, Any]) -> tuple[set[str], set[str], bool]:
    ask_ids: set[str] = set()
    for candidate in (
        row.get("ask_id"),
        raw.get("ask_id"),
        raw.get("askId"),
        row.get("event_id"),
        raw.get("event_id"),
    ):
        if isinstance(candidate, str) and candidate.strip() and candidate.strip().lower() != "none":
            ask_ids.add(candidate.strip())
    sessions: set[str] = set()
    _collect_session_ids(raw, sessions)
    attempts = raw.get("attempts")
    has_attempts = isinstance(attempts, list) and len(attempts) > 0
    linkage = bool(sessions) or has_attempts
    return ask_ids, sessions, linkage


def _autofix_details(raw: dict[str, Any]) -> tuple[int, list[str]]:
    rounds = _as_int(raw.get("autofix"))
    history = raw.get("autofix_history")
    if not isinstance(history, list):
        history = raw.get("autofix-history")
    causes: list[str] = []
    if isinstance(history, list):
        for entry in history:
            if isinstance(entry, dict):
                entry_causes = entry.get("causes") or entry.get("reasons") or entry.get("cause")
                if isinstance(entry_causes, list):
                    for cause in entry_causes:
                        if isinstance(cause, str) and cause.strip():
                            causes.append(cause.strip().lower())
                elif isinstance(entry_causes, str) and entry_causes.strip():
                    causes.append(entry_causes.strip().lower())
            elif isinstance(entry, str) and entry.strip():
                causes.append(entry.strip().lower())
    if not causes:
        reasons = raw.get("autofix_reasons") or raw.get("autofix-reasons")
        if isinstance(reasons, list):
            for reason in reasons:
                if not isinstance(reason, str):
                    continue
                lowered = reason.strip().lower()
                if not lowered:
                    continue
                if lowered in _CAUSES:
                    causes.append(lowered)
                elif "check" in lowered:
                    causes.append("check")
                elif "scope" in lowered or "outside" in lowered:
                    causes.append("scope")
                elif "claims" in lowered:
                    causes.append("claims")
                elif "red" in lowered:
                    causes.append("red")
                else:
                    causes.append("unknown")
    if rounds <= 0 and isinstance(history, list) and history:
        rounds = len(history)
    if rounds <= 0 and causes:
        rounds = 1
    return rounds, causes


def _session_maps(
    sessions: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str, str], dict[str, Any]], dict[str, dict[str, Any]]]:
    by_key: dict[tuple[str, str, str], dict[str, Any]] = {}
    by_id: dict[str, dict[str, Any]] = {}
    for row in sessions:
        host = str(row.get("host") or "")
        harness = str(row.get("harness") or "")
        session_id = str(row.get("session_id") or "")
        if session_id:
            by_key[(host, harness, session_id)] = row
            by_id.setdefault(session_id, row)
    return by_key, by_id


def _session_role(
    row: dict[str, Any],
    by_key: dict[tuple[str, str, str], dict[str, Any]],
    by_id: dict[str, dict[str, Any]],
) -> str:
    direct = str(row.get("role") or "").strip()
    if direct in ("lead", "hd_worker", "nested", "smoke"):
        return direct
    session_id = str(row.get("session_id") or "")
    if not session_id:
        return direct
    session = by_key.get(
        (str(row.get("host") or ""), str(row.get("harness") or ""), session_id)
    ) or by_id.get(session_id)
    if session is not None:
        found = str(session.get("role") or "").strip()
        if found:
            return found
    source = str(row.get("source") or "")
    if source in ("hd_journal", "hd_pi_session"):
        return "hd_worker"
    return direct or "unknown"


def _empty_spend_bucket() -> dict[str, Any]:
    return {
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "cost_usd_known": 0.0,
        "priced_entries": 0,
        "total_entries": 0,
        "price_coverage_pct": None,
        "by_host": {},
        "by_harness": {},
        "by_model": {},
    }


def _spend_bucket(entries: list[dict[str, Any]], extra_denominator: int = 0) -> dict[str, Any]:
    bucket = _empty_spend_bucket()
    by_host: Counter[str] = Counter()
    by_harness: Counter[str] = Counter()
    by_model: Counter[str] = Counter()
    host_cost: dict[str, float] = {}
    harness_cost: dict[str, float] = {}
    model_cost: dict[str, float] = {}
    host_priced: Counter[str] = Counter()
    harness_priced: Counter[str] = Counter()
    model_priced: Counter[str] = Counter()
    host_tokens: dict[str, dict[str, int]] = {}
    harness_tokens: dict[str, dict[str, int]] = {}
    model_tokens: dict[str, dict[str, int]] = {}

    def bump(store: dict[str, dict[str, int]], key: str, field: str, amount: int) -> None:
        store.setdefault(key, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
        store[key][field] += amount

    for entry in entries:
        tokens = {
            "input": _as_int(entry.get("input_tokens")),
            "output": _as_int(entry.get("output_tokens")),
            "cache_read": _as_int(entry.get("cache_read_tokens")),
            "cache_write": _as_int(entry.get("cache_write_tokens")),
        }
        for field, amount in tokens.items():
            bucket[field] += amount
            bucket[f"{field}_tokens"] += amount
        cost = _as_float(entry.get("cost_usd"))
        priced = cost is not None
        if priced and cost is not None:
            bucket["cost_usd_known"] = float(bucket["cost_usd_known"]) + cost
            bucket["priced_entries"] = int(bucket["priced_entries"]) + 1
        bucket["total_entries"] = int(bucket["total_entries"]) + 1
        host = str(entry.get("host") or "unknown") or "unknown"
        harness = str(entry.get("harness") or "unknown") or "unknown"
        model = str(entry.get("model") or "unknown") or "unknown"
        by_host[host] += 1
        by_harness[harness] += 1
        by_model[model] += 1
        if priced and cost is not None:
            host_cost[host] = host_cost.get(host, 0.0) + cost
            harness_cost[harness] = harness_cost.get(harness, 0.0) + cost
            model_cost[model] = model_cost.get(model, 0.0) + cost
            host_priced[host] += 1
            harness_priced[harness] += 1
            model_priced[model] += 1
        for field, amount in tokens.items():
            bump(host_tokens, host, field, amount)
            bump(harness_tokens, harness, field, amount)
            bump(model_tokens, model, field, amount)
    if extra_denominator:
        bucket["total_entries"] = int(bucket["total_entries"]) + extra_denominator
    total_entries = int(bucket["total_entries"])
    bucket["price_coverage_pct"] = _pct(float(bucket["priced_entries"]), float(total_entries))

    def breakdown(
        keys: Counter[str],
        costs: dict[str, float],
        priced: Counter[str],
        tokens_map: dict[str, dict[str, int]],
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key in sorted(keys):
            toks = tokens_map.get(key, {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0})
            result[key] = {
                "total_entries": keys[key],
                "priced_entries": priced.get(key, 0),
                "price_coverage_pct": _pct(float(priced.get(key, 0)), float(keys[key])),
                "cost_usd_known": float(costs.get(key, 0.0)),
                "input_tokens": toks["input"],
                "output_tokens": toks["output"],
                "cache_read_tokens": toks["cache_read"],
                "cache_write_tokens": toks["cache_write"],
                "input": toks["input"],
                "output": toks["output"],
                "cache_read": toks["cache_read"],
                "cache_write": toks["cache_write"],
            }
        return result

    bucket["by_host"] = breakdown(by_host, host_cost, host_priced, host_tokens)
    bucket["by_harness"] = breakdown(by_harness, harness_cost, harness_priced, harness_tokens)
    bucket["by_model"] = breakdown(by_model, model_cost, model_priced, model_tokens)
    return bucket


def _compute_window(
    conn: sqlite3.Connection,
    tables: dict[str, list[dict[str, Any]]],
    since_dt: datetime,
    until_dt: datetime,
    as_of_dt: datetime,
) -> dict[str, Any]:
    since_text = format_ts(since_dt)
    until_text = format_ts(until_dt)
    as_of_text = format_ts(as_of_dt)

    sessions = tables["lead_sessions"]
    turns = tables["lead_turns"]
    usages = tables["usage_entries"]
    hd_events = tables["hd_events"]
    sources = tables["sources"]
    prs = tables["gh_prs"]
    issues = tables["gh_issues"]

    by_key, by_id = _session_maps(sessions)

    usages_in = [row for row in usages if _in_window(row.get("ts"), since_dt, until_dt)]
    turns_in = [row for row in turns if _in_window(row.get("ts"), since_dt, until_dt)]
    asks: list[dict[str, Any]] = []
    ask_raws: list[dict[str, Any]] = []
    notes: list[dict[str, Any]] = []
    frictions: list[dict[str, Any]] = []
    rejected_events: list[dict[str, Any]] = []
    for row in hd_events:
        if not _in_window(row.get("ts"), since_dt, until_dt):
            continue
        event_name = str(row.get("event") or "").strip().lower()
        if event_name == "ask":
            asks.append(row)
            ask_raws.append(_raw_of(row))
        elif event_name == "note":
            notes.append(row)
        elif event_name == "friction":
            frictions.append(row)
        elif event_name == "rejected":
            rejected_events.append(row)

    usage_session_keys = {
        (
            str(row.get("host") or ""),
            str(row.get("harness") or ""),
            str(row.get("session_id") or ""),
        )
        for row in usages_in
    }
    usage_session_ids = {str(row.get("session_id") or "") for row in usages_in}
    turn_session_keys = {
        (
            str(row.get("host") or ""),
            str(row.get("harness") or ""),
            str(row.get("session_id") or ""),
        )
        for row in turns_in
    }

    def session_in_window(row: dict[str, Any]) -> bool:
        started = parse_ts(row.get("started_at"))
        ended = parse_ts(row.get("ended_at"))
        if started is not None and since_dt <= started < until_dt:
            return True
        if ended is not None and since_dt <= ended < until_dt:
            return True
        key = (
            str(row.get("host") or ""),
            str(row.get("harness") or ""),
            str(row.get("session_id") or ""),
        )
        if key in usage_session_keys or key in turn_session_keys:
            return True
        if str(row.get("session_id") or "") in usage_session_ids and (
            started is None or started < until_dt
        ):
            return True
        if started is not None and ended is not None:
            return started < until_dt and ended >= since_dt
        return False

    lead_sessions_in = [
        row
        for row in sessions
        if str(row.get("role") or "").strip() == "lead" and session_in_window(row)
    ]

    def turn_is_human(row: dict[str, Any]) -> bool:
        if _as_int(row.get("is_gate_feedback")):
            return False
        role = str(row.get("role") or "").strip().lower()
        if role in ("hd_worker", "nested", "smoke"):
            return False
        if role and role not in ("user", "human"):
            return False
        session = by_key.get(
            (
                str(row.get("host") or ""),
                str(row.get("harness") or ""),
                str(row.get("session_id") or ""),
            )
        ) or by_id.get(str(row.get("session_id") or ""))
        if session is not None:
            session_role = str(session.get("role") or "").strip()
            if session_role in ("hd_worker", "nested", "smoke"):
                return False
        return True

    human_turns_rows = [row for row in turns_in if turn_is_human(row)]
    human_turns_by_host: Counter[str] = Counter()
    human_turns_by_harness: Counter[str] = Counter()
    for row in human_turns_rows:
        human_turns_by_host[str(row.get("host") or "unknown") or "unknown"] += 1
        human_turns_by_harness[str(row.get("harness") or "unknown") or "unknown"] += 1

    lead_by_host: Counter[str] = Counter()
    lead_by_harness: Counter[str] = Counter()
    compactions_total = 0
    for row in lead_sessions_in:
        lead_by_host[str(row.get("host") or "unknown") or "unknown"] += 1
        lead_by_harness[str(row.get("harness") or "unknown") or "unknown"] += 1
        compactions_total += _as_int(row.get("compactions"))

    merged_prs = 0
    closed_unmerged_prs = 0
    open_prs = 0
    for row in prs:
        merged_at = row.get("merged_at")
        closed_at = row.get("closed_at")
        state = str(row.get("state") or "").strip().lower()
        is_merged = state == "merged" or bool(merged_at)
        if is_merged and _in_window(merged_at or closed_at, since_dt, until_dt):
            merged_prs += 1
        elif (
            (state == "closed" or (not state and closed_at))
            and not merged_at
            and not str(row.get("merge_commit_sha") or "")
            and _in_window(closed_at or row.get("updated_at"), since_dt, until_dt)
        ):
            closed_unmerged_prs += 1
        elif state == "open" and _in_window(row.get("created_at"), since_dt, until_dt):
            open_prs += 1

    issues_created = sum(
        1 for row in issues if _in_window(row.get("created_at"), since_dt, until_dt)
    )
    issues_closed = sum(1 for row in issues if _in_window(row.get("closed_at"), since_dt, until_dt))
    issues_reopened = 0
    for row in issues:
        events = _loads(row.get("reopened_events_json"), [])
        if isinstance(events, list):
            counted = False
            for event in events:
                if isinstance(event, dict):
                    ts_value = event.get("created_at") or event.get("ts") or event.get("timestamp")
                    if _in_window(ts_value, since_dt, until_dt):
                        issues_reopened += 1
                        counted = True
                elif (
                    isinstance(event, str)
                    and not counted
                    and _in_window(row.get("updated_at"), since_dt, until_dt)
                ):
                    issues_reopened += 1
                    counted = True

    try:
        keep = git_gh.compute_keep_rate_from_db(conn, since_text, until_text, as_of=as_of_text)
    except Exception:  # noqa: BLE001 - keep-rate must not abort the report
        keep = {
            "keep_rate_7d_pct": None,
            "keep_rate_14d_pct": None,
            "mature_7d_added": 0,
            "mature_14d_added": 0,
            "immature_7d_commits": 0,
            "immature_14d_commits": 0,
        }
    if not isinstance(keep, dict):
        keep = {}

    try:
        candidates = git_gh.find_implicit_rework_candidates(conn, since_text, until_text)
    except Exception:  # noqa: BLE001 - candidate scan must not abort the report
        candidates = []
    if not isinstance(candidates, list):
        candidates = []
    by_kind: Counter[str] = Counter()
    post_merge_prs: set[str] = set()
    post_merge_count = 0
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        kind = str(candidate.get("kind") or "unknown")
        by_kind[kind] += 1
        if kind == "post_merge_fix_72h":
            post_merge_count += 1
            for evidence in candidate.get("evidence_ids") or []:
                if isinstance(evidence, str) and evidence.startswith("pr:"):
                    post_merge_prs.add(evidence)
    fix_clusters = len(post_merge_prs) if post_merge_prs else post_merge_count

    outcomes_block: dict[str, Any] = {
        "merged_prs": merged_prs,
        "closed_unmerged_prs": closed_unmerged_prs,
        "open_prs": open_prs,
        "issues_created": issues_created,
        "issues_closed": issues_closed,
        "issues_reopened": issues_reopened,
        "keep_rate_7d_pct": keep.get("keep_rate_7d_pct"),
        "keep_rate_14d_pct": keep.get("keep_rate_14d_pct"),
        "mature_7d_added": _as_int(keep.get("mature_7d_added")),
        "mature_14d_added": _as_int(keep.get("mature_14d_added")),
        "immature_7d_commits": _as_int(keep.get("immature_7d_commits")),
        "immature_14d_commits": _as_int(keep.get("immature_14d_commits")),
        "post_merge_fix_72h_count": post_merge_count,
        "post_merge_fix_count": post_merge_count,
        "fix_clusters_72h": fix_clusters,
        "post_merge_fix_clusters": fix_clusters,
        "implicit_rework_total": len(candidates),
        "implicit_rework_candidates_count": len(candidates),
        "implicit_rework_by_kind": _sorted_counts(by_kind),
    }
    if keep.get("status"):
        outcomes_block["keep_rate_status"] = str(keep["status"])

    outcome_counts: Counter[str] = Counter()
    autonomy_by_host: dict[str, Counter[str]] = {}
    autonomy_by_harness: dict[str, Counter[str]] = {}
    ask_outcomes: list[str] = []
    for row, raw in zip(asks, ask_raws):
        outcome = _outcome_of(row, raw)
        ask_outcomes.append(outcome)
        outcome_counts[outcome] += 1
        host = str(row.get("host") or "unknown") or "unknown"
        harness = str(row.get("harness") or raw.get("harness") or raw.get("agent") or "unknown")
        autonomy_by_host.setdefault(host, Counter())[outcome] += 1
        autonomy_by_harness.setdefault(harness, Counter())[outcome] += 1

    def autonomy_summary(counter: Counter[str]) -> dict[str, Any]:
        counts = {name: int(counter.get(name, 0)) for name in _OUTCOMES}
        denominator = sum(counts[name] for name in _AUTONOMY_DENOMINATOR)
        return {
            **counts,
            "denominator": denominator,
            "autonomy_rate": _rate(float(counts["ok"]), float(denominator)),
        }

    autonomy_all = autonomy_summary(outcome_counts)
    autonomy_rate = autonomy_all["autonomy_rate"]

    def note_kind(row: dict[str, Any]) -> str:
        raw = _raw_of(row)
        kind = str(row.get("kind") or raw.get("kind") or "").strip()
        return kind or "unspecified"

    note_by_kind: Counter[str] = Counter(note_kind(row) for row in notes)
    friction_by_kind: Counter[str] = Counter(note_kind(row) for row in frictions)

    human_block: dict[str, Any] = {
        "lead_sessions": len(lead_sessions_in),
        "lead_sessions_by_host": _sorted_counts(lead_by_host),
        "lead_sessions_by_harness": _sorted_counts(lead_by_harness),
        "human_turns": len(human_turns_rows),
        "human_turns_by_host": _sorted_counts(human_turns_by_host),
        "human_turns_by_harness": _sorted_counts(human_turns_by_harness),
        "human_turns_per_merged_pr": (
            _rate(float(len(human_turns_rows)), float(merged_prs)) if merged_prs else None
        ),
        "autonomy_rate": autonomy_rate,
        "autonomy": autonomy_all,
        "autonomy_by_host": {
            key: autonomy_summary(value) for key, value in sorted(autonomy_by_host.items())
        },
        "autonomy_by_harness": {
            key: autonomy_summary(value) for key, value in sorted(autonomy_by_harness.items())
        },
        "compactions_per_lead_session": (
            _rate(float(compactions_total), float(len(lead_sessions_in)))
            if lead_sessions_in
            else None
        ),
        "compactions_total": compactions_total,
        "hd_note_count": len(notes),
        "hd_notes": len(notes),
        "note_count": len(notes),
        "hd_note_by_kind": _sorted_counts(note_by_kind),
        "notes_by_kind": _sorted_counts(note_by_kind),
        "hd_friction_count": len(frictions),
        "friction_count": len(frictions),
        "hd_friction_by_kind": _sorted_counts(friction_by_kind),
        "friction_by_kind": _sorted_counts(friction_by_kind),
    }

    autofix_asks = 0
    autofix_rounds = 0
    cause_counts: Counter[str] = Counter()
    check_timed_out_count = 0
    red_skip_counts: Counter[str] = Counter()
    model_s_values: list[float] = []
    gates_s_values: list[float] = []
    gate_values: dict[str, list[float]] = {name: [] for name in _GATES}
    fallback_asks = 0
    provider_error_asks = 0
    provider_error_events = 0
    wait_timeouts_total = 0
    blocked_ui_total = 0
    compaction_errors_total = 0
    auto_retries_total = 0
    gate_by_role: dict[str, dict[str, Any]] = {}
    gate_by_model: dict[str, dict[str, Any]] = {}

    def gate_bucket(store: dict[str, dict[str, Any]], key: str) -> dict[str, Any]:
        return store.setdefault(
            key,
            {
                "asks": 0,
                "autofix_asks": 0,
                "autofix_rate": None,
                "autofix_cause_breakdown": {
                    name: 0 for name in ("check", "scope", "claims", "red", "unknown")
                },
                "check_timed_out": 0,
                "check_timed_out_count": 0,
                "check_timed_out_rate": None,
                "provider_errors": 0,
                "red_skip_reasons": {},
                "_red_skip_counts": Counter(),
                "_model_s_values": [],
                "_gates_s_values": [],
                "_per_gate_values": {name: [] for name in _GATES},
            },
        )

    for row, raw, outcome in zip(asks, ask_raws, ask_outcomes):
        rounds, causes = _autofix_details(raw)
        is_autofix = rounds > 0
        if is_autofix:
            autofix_asks += 1
            autofix_rounds += rounds
            for cause in causes:
                cause_counts[cause if cause in _CAUSES else "unknown"] += 1
        timed_out = _truthy(raw.get("check_timed_out"))
        if timed_out:
            check_timed_out_count += 1
        red_skip = raw.get("red_skip_reason")
        if isinstance(red_skip, str) and red_skip.strip():
            red_skip_counts[red_skip.strip()] += 1
        elif red_skip is not None and str(red_skip).strip().lower() not in ("", "none", "null"):
            red_skip_counts[str(red_skip).strip()] += 1
        model_s = _as_float(raw.get("model_s"))
        if model_s is not None:
            model_s_values.append(model_s)
        gates_s = _as_float(raw.get("gates_s"))
        if gates_s is not None:
            gates_s_values.append(gates_s)
        timings = raw.get("gate_timings")
        if isinstance(timings, dict):
            for gate_name in _GATES:
                gate_value = _as_float(timings.get(gate_name))
                if gate_value is not None:
                    gate_values[gate_name].append(gate_value)
        fallback_errors = raw.get("fallback_errors")
        models_tried = raw.get("models")
        attempts_raw = raw.get("attempts")
        is_fallback = (
            (isinstance(fallback_errors, list) and len(fallback_errors) > 0)
            or (isinstance(models_tried, list) and len(models_tried) > 1)
            or (isinstance(attempts_raw, list) and len(attempts_raw) > 1)
        )
        if is_fallback:
            fallback_asks += 1
        if outcome == "provider_error":
            provider_error_asks += 1
        prov_list = raw.get("provider_errors")
        if isinstance(prov_list, list):
            provider_error_events += len(prov_list)
        wait_timeouts_total += _as_int(raw.get("wait_timeouts"))
        blocked_ui_total += _as_int(raw.get("blocked_ui_count"))
        compaction_errors_total += _as_int(raw.get("compaction_errors"))
        auto_retries_total += _as_int(raw.get("auto_retries"))

        role_key = str(row.get("role") or raw.get("role") or "unknown") or "unknown"
        model_key = str(row.get("model") or raw.get("model") or "unknown") or "unknown"
        red_skip_key = ""
        if isinstance(red_skip, str) and red_skip.strip():
            red_skip_key = red_skip.strip()
        elif red_skip is not None and str(red_skip).strip().lower() not in ("", "none", "null"):
            red_skip_key = str(red_skip).strip()
        for store_map, key in ((gate_by_role, role_key), (gate_by_model, model_key)):
            bucket = gate_bucket(store_map, key)
            bucket["asks"] = int(bucket["asks"]) + 1
            if is_autofix:
                bucket["autofix_asks"] = int(bucket["autofix_asks"]) + 1
                breakdown = bucket["autofix_cause_breakdown"]
                if isinstance(breakdown, dict):
                    for cause in causes:
                        cause_key = cause if cause in _CAUSES else "unknown"
                        breakdown[cause_key] = int(breakdown.get(cause_key, 0)) + 1
            if timed_out:
                bucket["check_timed_out"] = int(bucket["check_timed_out"]) + 1
                bucket["check_timed_out_count"] = int(bucket["check_timed_out_count"]) + 1
            if red_skip_key:
                red_counts = bucket["_red_skip_counts"]
                if isinstance(red_counts, Counter):
                    red_counts[red_skip_key] += 1
            if model_s is not None:
                bucket["_model_s_values"].append(model_s)
            if gates_s is not None:
                bucket["_gates_s_values"].append(gates_s)
            timings_bucket = raw.get("gate_timings")
            if isinstance(timings_bucket, dict):
                per_gate = bucket["_per_gate_values"]
                if isinstance(per_gate, dict):
                    for gate_name in _GATES:
                        gate_value = _as_float(timings_bucket.get(gate_name))
                        if gate_value is not None and isinstance(per_gate.get(gate_name), list):
                            per_gate[gate_name].append(gate_value)
            if outcome == "provider_error":
                bucket["provider_errors"] = int(bucket["provider_errors"]) + 1
    for store_map in (gate_by_role, gate_by_model):
        for bucket in store_map.values():
            bucket["autofix_rate"] = _rate(float(bucket["autofix_asks"]), float(bucket["asks"]))
            bucket["check_timed_out_rate"] = _rate(
                float(bucket["check_timed_out_count"]), float(bucket["asks"])
            )
            breakdown = bucket.get("autofix_cause_breakdown")
            if isinstance(breakdown, dict):
                bucket["autofix_by_cause"] = dict(breakdown)
            red_counts = bucket.pop("_red_skip_counts", Counter())
            bucket["red_skip_reasons"] = (
                _sorted_counts(red_counts) if isinstance(red_counts, Counter) else {}
            )
            bucket["model_s"] = _timing_stats(bucket.pop("_model_s_values", []))
            bucket["gates_s"] = _timing_stats(bucket.pop("_gates_s_values", []))
            per_gate_values = bucket.pop("_per_gate_values", {})
            per_gate_stats = {
                name: _timing_stats(
                    per_gate_values.get(name, []) if isinstance(per_gate_values, dict) else []
                )
                for name in _GATES
            }
            bucket["per_gate_timings"] = per_gate_stats
            bucket["gate_timings"] = dict(per_gate_stats)

    rejected_by_kind: Counter[str] = Counter()
    for row in rejected_events:
        rejected_by_kind[note_kind(row)] += 1

    gates_block: dict[str, Any] = {
        "asks": len(asks),
        "asks_total": len(asks),
        "autofix_asks": autofix_asks,
        "autofix_rounds": autofix_rounds,
        "autofix_rate": _rate(float(autofix_asks), float(len(asks))),
        "autofix_cause_breakdown": {
            name: int(cause_counts.get(name, 0))
            for name in ("check", "scope", "claims", "red", "unknown")
        },
        "autofix_by_cause": {
            name: int(cause_counts.get(name, 0))
            for name in ("check", "scope", "claims", "red", "unknown")
        },
        "rejected_count": len(rejected_events),
        "rejected_by_kind": _sorted_counts(rejected_by_kind),
        "check_timed_out_count": check_timed_out_count,
        "check_timed_out_rate": _rate(float(check_timed_out_count), float(len(asks))),
        "red_skip_reason_breakdown": _sorted_counts(red_skip_counts),
        "red_skip_reasons": _sorted_counts(red_skip_counts),
        "model_s": _timing_stats(model_s_values),
        "gates_s": _timing_stats(gates_s_values),
        "model_s_median": _median(model_s_values),
        "model_s_p90": _p90(model_s_values),
        "gates_s_median": _median(gates_s_values),
        "gates_s_p90": _p90(gates_s_values),
        "per_gate_timings": {name: _timing_stats(gate_values[name]) for name in _GATES},
        "gate_timings": {name: _timing_stats(gate_values[name]) for name in _GATES},
        "by_role": {key: gate_by_role[key] for key in sorted(gate_by_role)},
        "by_model": {key: gate_by_model[key] for key in sorted(gate_by_model)},
    }
    for gate_name in _GATES:
        gates_block[gate_name] = _timing_stats(gate_values[gate_name])

    worker_usage_by_host_ask: set[tuple[str, str]] = set()
    worker_usage_by_host_session_empty_ask: set[tuple[str, str]] = set()
    for entry in usages:
        if _session_role(entry, by_key, by_id) != "hd_worker":
            continue
        entry_host = str(entry.get("host") or "")
        ask_id_value = str(entry.get("ask_id") or "").strip()
        session_value = str(entry.get("session_id") or "").strip()
        if ask_id_value:
            worker_usage_by_host_ask.add((entry_host, ask_id_value))
        elif session_value:
            worker_usage_by_host_session_empty_ask.add((entry_host, session_value))

    unpriced_missing = 0
    for row, raw, outcome in zip(asks, ask_raws, ask_outcomes):
        if outcome == "provider_error":
            continue
        ask_host = str(row.get("host") or "")
        ask_ids, session_ids, _linkage = _ask_linkage(row, raw)
        matched = any((ask_host, ask_id) in worker_usage_by_host_ask for ask_id in ask_ids)
        if not matched:
            matched = any(
                (ask_host, session_id) in worker_usage_by_host_session_empty_ask
                for session_id in session_ids
            )
        if not matched:
            unpriced_missing += 1

    lead_entries: list[dict[str, Any]] = []
    worker_entries: list[dict[str, Any]] = []
    other_entries: list[dict[str, Any]] = []
    for entry in usages_in:
        role = _session_role(entry, by_key, by_id)
        if role == "lead":
            lead_entries.append(entry)
        elif role == "hd_worker":
            worker_entries.append(entry)
        else:
            other_entries.append(entry)

    leads_bucket = _spend_bucket(lead_entries)
    workers_bucket = _spend_bucket(worker_entries, unpriced_missing)
    workers_bucket["unpriced_or_missing_usage_asks"] = unpriced_missing
    leads_bucket["unpriced_or_missing_usage_asks"] = 0
    other_bucket = _spend_bucket(other_entries)
    overall_bucket = _spend_bucket(usages_in, unpriced_missing)

    stale_hosts: list[dict[str, Any]] = []
    all_sources: list[dict[str, Any]] = []
    for row in sorted(
        sources, key=lambda r: (str(r.get("host") or ""), str(r.get("source") or ""))
    ):
        entry_info = {
            "host": str(row.get("host") or ""),
            "source": str(row.get("source") or ""),
            "status": str(row.get("status") or ""),
            "last_synced_at": str(row.get("last_synced_at") or ""),
            "cursor": str(row.get("cursor") or ""),
            "error": str(row.get("error") or ""),
        }
        all_sources.append(entry_info)
        if entry_info["status"] == "offline":
            stale_hosts.append(
                {
                    "host": entry_info["host"],
                    "source": entry_info["source"],
                    "status": entry_info["status"],
                    "last_synced_at": entry_info["last_synced_at"],
                    "error": entry_info["error"],
                }
            )

    health_block: dict[str, Any] = {
        "provider_errors": provider_error_asks,
        "provider_error_asks": provider_error_asks,
        "provider_error_events": provider_error_events,
        "fallback_asks": fallback_asks,
        "fallback_rate": _rate(float(fallback_asks), float(len(asks))),
        "wait_timeouts": wait_timeouts_total,
        "blocked_ui_count": blocked_ui_total,
        "compaction_errors": compaction_errors_total,
        "auto_retries": auto_retries_total,
        "check_timed_out": check_timed_out_count,
        "check_timed_out_count": check_timed_out_count,
        "check_timed_out_rate": _rate(float(check_timed_out_count), float(len(asks))),
    }

    economics_block: dict[str, Any] = {
        "leads": leads_bucket,
        "hd_workers": workers_bucket,
        "other": other_bucket,
        "overall": overall_bucket,
        "health": health_block,
        "total_entries": int(overall_bucket["total_entries"]),
        "priced_entries": int(overall_bucket["priced_entries"]),
        "price_coverage_pct": overall_bucket["price_coverage_pct"],
        "cost_usd_known": float(overall_bucket["cost_usd_known"]),
    }

    in_window_review_ids: set[tuple[str, str]] = set()
    out_of_window_review_ids: set[tuple[str, str]] = set()
    in_window_host_repo_branches: set[tuple[str, str, str]] = set()
    for row in hd_events:
        is_ask_event = str(row.get("event") or "").strip().lower() == "ask"
        review_id_value = str(row.get("review_id") or "").strip()
        host_value = str(row.get("host") or "")
        branch_value = str(row.get("branch") or "").strip()
        if _in_window(row.get("ts"), since_dt, until_dt):
            if is_ask_event and review_id_value:
                in_window_review_ids.add((host_value, review_id_value))
            if is_ask_event and branch_value:
                in_window_host_repo_branches.add((host_value, _loop_repo_key(row), branch_value))
        elif review_id_value:
            out_of_window_review_ids.add((host_value, review_id_value))
    out_of_window_review_ids -= in_window_review_ids
    hd_reviews = tables.get("hd_reviews") or []
    in_window_reviews: list[dict[str, Any]] = []
    for row in hd_reviews:
        ts_value = row.get("ts")
        if ts_value is not None and str(ts_value).strip() != "":
            if _in_window(ts_value, since_dt, until_dt):
                in_window_reviews.append(row)
            continue
        host_value = str(row.get("host") or "")
        review_id_value = str(row.get("review_id") or "").strip()
        branch_value = str(row.get("branch") or "").strip()
        if review_id_value and (host_value, review_id_value) in in_window_review_ids:
            in_window_reviews.append(row)
        elif review_id_value and (host_value, review_id_value) in out_of_window_review_ids:
            continue
        elif (
            branch_value
            and (
                host_value,
                _loop_repo_key(row),
                branch_value,
            )
            in in_window_host_repo_branches
        ):
            in_window_reviews.append(row)
    review_rounds_by_branch: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in in_window_reviews:
        branch_value = str(row.get("branch") or "").strip()
        if not branch_value:
            continue
        head_value = str(row.get("head") or "").strip()
        round_key = head_value or f"key:{row.get('review_key') or ''}"
        review_rounds_by_branch[(_loop_repo_key(row), branch_value)].add(round_key)
    round_counts = [len(rounds) for rounds in review_rounds_by_branch.values()]
    reviewed_branches = len(review_rounds_by_branch)
    r2_plus_branches = sum(1 for count in round_counts if count >= 2)
    reviews_block: dict[str, Any] = {
        "total_reviews": len(in_window_reviews),
        "reviewed_branches": reviewed_branches,
        "r2_plus_branches": r2_plus_branches,
        "r2_rate": _rate(float(r2_plus_branches), float(reviewed_branches)),
        "rounds_per_branch": _count_stats(round_counts),
    }
    branch_starts: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    branch_ends: dict[tuple[str, str], list[datetime]] = defaultdict(list)
    branch_worker_counts: dict[tuple[str, str], int] = defaultdict(int)
    branch_sidekick_counts: dict[tuple[str, str], int] = defaultdict(int)
    branch_keys: dict[tuple[str, str], None] = {}
    unbranched_asks = 0
    for row, raw in zip(asks, ask_raws):
        branch_value = str(row.get("branch") or "").strip()
        if not branch_value:
            unbranched_asks += 1
            continue
        loop_branch_key = (_loop_repo_key(row), branch_value)
        branch_keys.setdefault(loop_branch_key, None)
        end_dt = (
            parse_ts(raw.get("gate_end_ts"))
            or parse_ts(raw.get("reply_ts"))
            or parse_ts(row.get("ts"))
        )
        start_dt = parse_ts(raw.get("submit_ts"))
        if start_dt is None and end_dt is not None:
            dur = max(
                0.0,
                (_as_float(raw.get("model_s")) or 0.0) + (_as_float(raw.get("gates_s")) or 0.0),
            )
            if dur > 0:
                try:
                    start_dt = end_dt - timedelta(seconds=dur)
                except OverflowError:
                    start_dt = end_dt
            else:
                start_dt = end_dt
        if start_dt is not None:
            branch_starts[loop_branch_key].append(start_dt)
        if end_dt is not None:
            branch_ends[loop_branch_key].append(end_dt)
        role_value = str(row.get("role") or raw.get("role") or "").strip().lower()
        if role_value == "worker":
            branch_worker_counts[loop_branch_key] += 1
        elif role_value == "sidekick":
            branch_sidekick_counts[loop_branch_key] += 1
        else:
            branch_worker_counts.setdefault(loop_branch_key, 0)
            branch_sidekick_counts.setdefault(loop_branch_key, 0)
    branch_wall_values: list[float] = []
    for wall_key in branch_keys:
        starts = branch_starts.get(wall_key) or []
        ends = branch_ends.get(wall_key) or []
        if starts and ends:
            branch_wall_values.append(max(0.0, (max(ends) - min(starts)).total_seconds()))
    worker_counts = [int(branch_worker_counts.get(wall_key, 0)) for wall_key in branch_keys]
    sidekick_counts = [int(branch_sidekick_counts.get(wall_key, 0)) for wall_key in branch_keys]
    branches_with_workers = sum(1 for count in worker_counts if count >= 1)
    multi_worker_branches = sum(1 for count in worker_counts if count > 1)
    branches_block: dict[str, Any] = {
        "branches_count": len(branch_keys),
        "unbranched_asks": unbranched_asks,
        "wall_clock_s": _timing_stats(branch_wall_values),
        "worker_asks_per_branch": _count_stats(worker_counts),
        "sidekick_asks_per_branch": _count_stats(sidekick_counts),
        "branches_with_workers": branches_with_workers,
        "multi_worker_branches": multi_worker_branches,
        "multi_worker_branch_rate": _rate(
            float(multi_worker_branches), float(branches_with_workers)
        ),
    }
    loop_block: dict[str, Any] = {"reviews": reviews_block, "branches": branches_block}

    return {
        "since": since_text,
        "until": until_text,
        "as_of": as_of_text,
        "outcomes": outcomes_block,
        "human_attention": human_block,
        "gates": gates_block,
        "loop": loop_block,
        "economics": economics_block,
        "health": health_block,
        "leads": leads_bucket,
        "hd_workers": workers_bucket,
        "stale_hosts": stale_hosts,
        "sources": all_sources,
        "merged_prs": merged_prs,
        "closed_unmerged_prs": closed_unmerged_prs,
        "issues_created": issues_created,
        "issues_closed": issues_closed,
        "issues_reopened": issues_reopened,
        "keep_rate_7d_pct": outcomes_block["keep_rate_7d_pct"],
        "keep_rate_14d_pct": outcomes_block["keep_rate_14d_pct"],
        "mature_7d_added": outcomes_block["mature_7d_added"],
        "mature_14d_added": outcomes_block["mature_14d_added"],
        "immature_7d_commits": outcomes_block["immature_7d_commits"],
        "immature_14d_commits": outcomes_block["immature_14d_commits"],
        "lead_sessions": human_block["lead_sessions"],
        "human_turns": human_block["human_turns"],
        "human_turns_per_merged_pr": human_block["human_turns_per_merged_pr"],
        "autonomy_rate": autonomy_rate,
        "asks": len(asks),
        "provider_errors": provider_error_asks,
        "price_coverage_pct": overall_bucket["price_coverage_pct"],
        "cost_usd_known": float(overall_bucket["cost_usd_known"]),
        "priced_entries": int(overall_bucket["priced_entries"]),
        "total_entries": int(overall_bucket["total_entries"]),
    }


def _prev_coverage(
    tables: dict[str, list[dict[str, Any]]],
    prev_since: datetime,
    prev_until: datetime,
) -> str:
    total = 0
    total += sum(
        1 for row in tables["usage_entries"] if _in_window(row.get("ts"), prev_since, prev_until)
    )
    total += sum(
        1
        for row in tables["hd_events"]
        if str(row.get("event") or "").strip().lower() == "ask"
        and _in_window(row.get("ts"), prev_since, prev_until)
    )
    total += sum(
        1 for row in tables["lead_turns"] if _in_window(row.get("ts"), prev_since, prev_until)
    )
    total += sum(
        1
        for row in tables["gh_prs"]
        if _in_window(row.get("merged_at"), prev_since, prev_until)
        or _in_window(row.get("closed_at"), prev_since, prev_until)
    )
    total += sum(
        1
        for row in tables["gh_issues"]
        if _in_window(row.get("created_at"), prev_since, prev_until)
        or _in_window(row.get("closed_at"), prev_since, prev_until)
    )
    total += sum(
        1 for row in tables["git_commits"] if _in_window(row.get("ts"), prev_since, prev_until)
    )
    total += sum(
        1
        for row in (tables.get("hd_reviews") or [])
        if _in_window(row.get("ts"), prev_since, prev_until)
    )
    if total <= 0:
        return "missing"
    any_incomplete = False
    for row in tables["sources"]:
        cursor_dt = parse_ts(row.get("cursor"))
        if cursor_dt is None:
            continue
        source_name = str(row.get("source") or "").strip().lower()
        host_name = str(row.get("host") or "").strip().lower()
        if source_name == "github" or host_name == "github.com":
            if cursor_dt < prev_until:
                any_incomplete = True
        elif cursor_dt > prev_since:
            any_incomplete = True
    if any_incomplete:
        return "partial"
    return "complete"


def _prior_retro_applied(
    tables: dict[str, list[dict[str, Any]]], prev_since: datetime, since_dt: datetime
) -> list[Any]:
    applied_items: list[Any] = []
    rows = sorted(
        tables["retro_log_entries"],
        key=lambda r: (
            str(r.get("ts") or r.get("date") or ""),
            str(r.get("host") or ""),
            str(r.get("entry_key") or ""),
        ),
    )
    for row in rows:
        moment = parse_ts(row.get("ts")) or parse_ts(row.get("date"))
        if moment is None or not (prev_since <= moment < since_dt):
            continue
        applied = _loads(row.get("applied_json"), [])
        if isinstance(applied, list):
            for item in applied:
                applied_items.append(schema.redact_obj(item))
    return applied_items


def _delta(current: Any, previous: Any) -> float | None:
    if isinstance(current, bool) or isinstance(previous, bool):
        return None
    if isinstance(current, (int, float)) and isinstance(previous, (int, float)):
        return float(current) - float(previous)
    return None


_DELTA_PATHS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("merged_prs", ("merged_prs",)),
    ("closed_unmerged_prs", ("closed_unmerged_prs",)),
    ("issues_created", ("issues_created",)),
    ("issues_closed", ("issues_closed",)),
    ("issues_reopened", ("issues_reopened",)),
    ("keep_rate_7d_pct", ("keep_rate_7d_pct",)),
    ("keep_rate_14d_pct", ("keep_rate_14d_pct",)),
    ("lead_sessions", ("lead_sessions",)),
    ("human_turns", ("human_turns",)),
    ("human_turns_per_merged_pr", ("human_turns_per_merged_pr",)),
    ("autonomy_rate", ("autonomy_rate",)),
    ("asks", ("asks",)),
    ("provider_errors", ("provider_errors",)),
    ("leads_cost_usd_known", ("leads", "cost_usd_known")),
    ("hd_workers_cost_usd_known", ("hd_workers", "cost_usd_known")),
    ("cost_usd_known", ("cost_usd_known",)),
    ("total_entries", ("total_entries",)),
    ("priced_entries", ("priced_entries",)),
    ("review_r2_rate", ("loop", "reviews", "r2_rate")),
    ("branch_wall_clock_median_s", ("loop", "branches", "wall_clock_s", "median_s")),
    ("branch_worker_asks_median", ("loop", "branches", "worker_asks_per_branch", "median")),
)


def _get_path(report: dict[str, Any], path: tuple[str, ...]) -> Any:
    current: Any = report
    for part in path:
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def compute_report(
    store: Any,
    since: Any,
    until: Any,
    *,
    as_of: Any = None,
    compare_prev: bool = False,
) -> dict[str, Any]:
    conn = _conn_of(store)
    since_dt, until_dt, as_of_dt = _resolve_window(since, until, as_of)
    tables = _all_tables(conn)
    report = _compute_window(conn, tables, since_dt, until_dt, as_of_dt)
    report["prev_window_coverage"] = None
    report["comparison"] = None
    report["deltas"] = {}
    report["prior_retro_applied"] = []
    report["prev_retro_applied"] = []
    if compare_prev:
        duration = until_dt - since_dt
        prev_since = since_dt - duration
        prev_until = since_dt
        coverage = _prev_coverage(tables, prev_since, prev_until)
        prev_report: dict[str, Any] | None = None
        deltas: dict[str, float | None] = {}
        prior_applied = _prior_retro_applied(tables, prev_since, since_dt)
        if coverage == "missing":
            prev_report = _compute_window(conn, tables, prev_since, prev_until, as_of_dt)
            for name, _path in _DELTA_PATHS:
                deltas[name] = None
        else:
            prev_report = _compute_window(conn, tables, prev_since, prev_until, as_of_dt)
            for name, path in _DELTA_PATHS:
                deltas[name] = _delta(
                    _get_path(report, path),
                    _get_path(prev_report, path) if prev_report is not None else None,
                )
        comparison = {
            "prev_window_coverage": coverage,
            "coverage": coverage,
            "prev_window": {"since": format_ts(prev_since), "until": format_ts(prev_until)},
            "prev_since": format_ts(prev_since),
            "prev_until": format_ts(prev_until),
            "deltas": deltas,
            "prev_report": prev_report,
            "prior_retro_applied": prior_applied,
            "prev_retro_applied": list(prior_applied),
            "retired_applied": list(prior_applied),
        }
        report["prev_window_coverage"] = coverage
        report["comparison"] = comparison
        report["prev_report"] = prev_report
        report["deltas"] = deltas
        report["prior_retro_applied"] = prior_applied
        report["prev_retro_applied"] = list(prior_applied)
    return report


def _fmt_num(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def render_markdown(report: dict[str, Any]) -> str:
    outcomes: dict[str, Any] = _as_dict(report.get("outcomes"))
    human: dict[str, Any] = _as_dict(report.get("human_attention"))
    gates: dict[str, Any] = _as_dict(report.get("gates"))
    economics: dict[str, Any] = _as_dict(report.get("economics"))
    leads: dict[str, Any] = _as_dict(economics.get("leads"))
    workers: dict[str, Any] = _as_dict(economics.get("hd_workers"))
    health: dict[str, Any] = _as_dict(economics.get("health"))
    loop: dict[str, Any] = _as_dict(report.get("loop"))
    loop_reviews: dict[str, Any] = _as_dict(loop.get("reviews"))
    loop_branches: dict[str, Any] = _as_dict(loop.get("branches"))
    lines: list[str] = []
    lines.append("# Retro metrics")
    lines.append("")
    lines.append(
        f"Window: {report.get('since', '')} .. {report.get('until', '')} "
        f"(as of {report.get('as_of', '')})"
    )
    lines.append("")
    lines.append("## Outcomes & Keep Rate")
    lines.append("")
    lines.append(f"- merged PRs: {_fmt_num(outcomes.get('merged_prs'))}")
    lines.append(f"- closed unmerged PRs: {_fmt_num(outcomes.get('closed_unmerged_prs'))}")
    lines.append(f"- issues created: {_fmt_num(outcomes.get('issues_created'))}")
    lines.append(f"- issues closed: {_fmt_num(outcomes.get('issues_closed'))}")
    lines.append(f"- issues reopened: {_fmt_num(outcomes.get('issues_reopened'))}")
    lines.append(f"- keep rate 7d (%): {_fmt_num(outcomes.get('keep_rate_7d_pct'))}")
    lines.append(f"- keep rate 14d (%): {_fmt_num(outcomes.get('keep_rate_14d_pct'))}")
    lines.append(f"- immature 7d commits: {_fmt_num(outcomes.get('immature_7d_commits'))}")
    lines.append(f"- immature 14d commits: {_fmt_num(outcomes.get('immature_14d_commits'))}")
    lines.append(
        f"- 72h post-merge fix clusters: {_fmt_num(outcomes.get('fix_clusters_72h'))} "
        f"({_fmt_num(outcomes.get('post_merge_fix_72h_count'))} commits)"
    )
    lines.append(f"- implicit rework candidates: {_fmt_num(outcomes.get('implicit_rework_total'))}")
    lines.append("")
    lines.append("## Human Attention & Autonomy")
    lines.append("")
    lines.append(f"- lead sessions: {_fmt_num(human.get('lead_sessions'))}")
    lines.append(f"- human turns: {_fmt_num(human.get('human_turns'))}")
    lines.append(f"- human turns per merged PR: {_fmt_num(human.get('human_turns_per_merged_pr'))}")
    lines.append(f"- autonomy rate: {_fmt_num(human.get('autonomy_rate'))}")
    lines.append(
        f"- compactions per lead session: {_fmt_num(human.get('compactions_per_lead_session'))}"
    )
    lines.append(f"- hd notes: {_fmt_num(human.get('hd_note_count'))}")
    lines.append(f"- hd friction: {_fmt_num(human.get('hd_friction_count'))}")
    lines.append("")
    lines.append("## Gate ROI & Unhobbling")
    lines.append("")
    lines.append(f"- asks: {_fmt_num(gates.get('asks'))}")
    lines.append(f"- autofix rate: {_fmt_num(gates.get('autofix_rate'))}")
    lines.append(f"- rejected: {_fmt_num(gates.get('rejected_count'))}")
    lines.append(
        f"- check timed out: {_fmt_num(gates.get('check_timed_out_count'))} "
        f"({_fmt_num(gates.get('check_timed_out_rate'))})"
    )
    model_s: dict[str, Any] = _as_dict(gates.get("model_s"))
    gates_s: dict[str, Any] = _as_dict(gates.get("gates_s"))
    lines.append(
        f"- model_s median/p90: {_fmt_num(model_s.get('median_s'))}/"
        f"{_fmt_num(model_s.get('p90_s'))}"
    )
    lines.append(
        f"- gates_s median/p90: {_fmt_num(gates_s.get('median_s'))}/"
        f"{_fmt_num(gates_s.get('p90_s'))}"
    )
    for label, key in (("role", "by_role"), ("model", "by_model")):
        buckets: dict[str, Any] = _as_dict(gates.get(key))
        if not buckets:
            continue
        lines.append(f"- gate ROI by {label}:")
        for bucket_key in sorted(buckets):
            bucket: dict[str, Any] = _as_dict(buckets.get(bucket_key))
            causes: dict[str, Any] = _as_dict(bucket.get("autofix_cause_breakdown"))
            cause_text = ",".join(
                f"{cause_name}={_fmt_num(causes.get(cause_name))}"
                for cause_name in ("check", "scope", "claims", "red", "unknown")
            )
            bucket_model_s: dict[str, Any] = _as_dict(bucket.get("model_s"))
            bucket_gates_s: dict[str, Any] = _as_dict(bucket.get("gates_s"))
            red_reasons: dict[str, Any] = _as_dict(bucket.get("red_skip_reasons"))
            red_text = ",".join(
                f"{reason}={_fmt_num(red_reasons.get(reason))}" for reason in sorted(red_reasons)
            )
            lines.append(
                f"  - {bucket_key}: asks {_fmt_num(bucket.get('asks'))}, "
                f"autofix rate {_fmt_num(bucket.get('autofix_rate'))}, "
                f"check timed out rate {_fmt_num(bucket.get('check_timed_out_rate'))}, "
                f"causes {cause_text}, "
                f"model_s median {_fmt_num(bucket_model_s.get('median_s'))}, "
                f"gates_s median {_fmt_num(bucket_gates_s.get('median_s'))}"
                + (f", red_skip {red_text}" if red_text else "")
            )
    rounds_stats: dict[str, Any] = _as_dict(loop_reviews.get("rounds_per_branch"))
    wall_clock: dict[str, Any] = _as_dict(loop_branches.get("wall_clock_s"))
    worker_asks_stats: dict[str, Any] = _as_dict(loop_branches.get("worker_asks_per_branch"))
    sidekick_asks_stats: dict[str, Any] = _as_dict(loop_branches.get("sidekick_asks_per_branch"))
    lines.append("")
    lines.append("## Loop Efficiency")
    lines.append("")
    lines.append(f"- reviewed branches: {_fmt_num(loop_reviews.get('reviewed_branches'))}")
    lines.append(
        f"- R2+ branches: {_fmt_num(loop_reviews.get('r2_plus_branches'))} "
        f"(R2 rate {_fmt_num(loop_reviews.get('r2_rate'))})"
    )
    lines.append(f"- total reviews: {_fmt_num(loop_reviews.get('total_reviews'))}")
    lines.append(
        f"- review rounds per branch median/p90: {_fmt_num(rounds_stats.get('median'))}/"
        f"{_fmt_num(rounds_stats.get('p90'))}"
    )
    lines.append(
        f"- branches: {_fmt_num(loop_branches.get('branches_count'))}, "
        f"unbranched asks: {_fmt_num(loop_branches.get('unbranched_asks'))}"
    )
    lines.append(
        f"- multi-worker branch rate: {_fmt_num(loop_branches.get('multi_worker_branch_rate'))} "
        f"({_fmt_num(loop_branches.get('multi_worker_branches'))}/"
        f"{_fmt_num(loop_branches.get('branches_with_workers'))})"
    )
    lines.append(
        f"- branch wall_clock_s median/p90: {_fmt_num(wall_clock.get('median_s'))}/"
        f"{_fmt_num(wall_clock.get('p90_s'))}"
    )
    lines.append(
        f"- worker asks per branch median/p90: {_fmt_num(worker_asks_stats.get('median'))}/"
        f"{_fmt_num(worker_asks_stats.get('p90'))}"
    )
    lines.append(
        f"- sidekick asks per branch median/p90: {_fmt_num(sidekick_asks_stats.get('median'))}/"
        f"{_fmt_num(sidekick_asks_stats.get('p90'))}"
    )
    lines.append("")
    lines.append("## Economics & Health")
    lines.append("")
    lines.append(
        f"- leads cost (known): ${_fmt_num(leads.get('cost_usd_known'))}, "
        f"coverage {_fmt_num(leads.get('price_coverage_pct'))}% "
        f"({_fmt_num(leads.get('priced_entries'))}/{_fmt_num(leads.get('total_entries'))})"
    )
    lines.append(
        f"- hd workers cost (known): ${_fmt_num(workers.get('cost_usd_known'))}, "
        f"coverage {_fmt_num(workers.get('price_coverage_pct'))}% "
        f"({_fmt_num(workers.get('priced_entries'))}/{_fmt_num(workers.get('total_entries'))}), "
        f"unpriced/missing asks {_fmt_num(workers.get('unpriced_or_missing_usage_asks'))}"
    )
    lines.append(f"- provider errors: {_fmt_num(health.get('provider_errors'))}")
    lines.append(f"- fallback rate: {_fmt_num(health.get('fallback_rate'))}")
    lines.append(f"- wait timeouts: {_fmt_num(health.get('wait_timeouts'))}")
    lines.append(f"- blocked UI: {_fmt_num(health.get('blocked_ui_count'))}")
    lines.append(f"- compaction errors: {_fmt_num(health.get('compaction_errors'))}")
    lines.append(f"- auto retries: {_fmt_num(health.get('auto_retries'))}")
    stale = report.get("stale_hosts")
    if isinstance(stale, list) and stale:
        lines.append("")
        lines.append("## Stale hosts")
        lines.append("")
        for entry in stale:
            if isinstance(entry, dict):
                lines.append(
                    f"- {entry.get('host', '')} ({entry.get('source', '')}): "
                    f"last synced {entry.get('last_synced_at', '')} "
                    f"error: {entry.get('error', '')}"
                )
    comparison = report.get("comparison")
    if isinstance(comparison, dict):
        lines.append("")
        lines.append("## Week over week")
        lines.append("")
        lines.append(f"- previous window coverage: {comparison.get('prev_window_coverage', 'n/a')}")
        deltas: dict[str, Any] = _as_dict(comparison.get("deltas"))
        for key in sorted(deltas):
            lines.append(f"- delta {key}: {_fmt_num(deltas.get(key))}")
        prior = comparison.get("prior_retro_applied")
        if isinstance(prior, list) and prior:
            lines.append("- prior retro applied:")
            for item in prior:
                lines.append(f"  - {item}")
    return "\n".join(lines) + "\n"


def _bounded_text(value: Any) -> str:
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    return schema.bound_excerpt(schema.redact_text(value))


def _issue_ids(value: Any) -> list[Any]:
    parsed = _loads(value, [])
    result: list[Any] = []
    if isinstance(parsed, list):
        for item in parsed:
            if isinstance(item, dict):
                number = item.get("number") or item.get("id")
                if number is not None:
                    result.append(number)
            elif isinstance(item, (int, str)):
                result.append(item)
    elif isinstance(parsed, (int, str)):
        result.append(parsed)
    return result


def _changed_files(value: Any, limit: int = 50) -> list[str]:
    parsed = _loads(value, [])
    files: list[str] = []
    if isinstance(parsed, list):
        for item in parsed:
            path = ""
            if isinstance(item, str):
                path = item
            elif isinstance(item, dict):
                for key in ("path", "filename", "file", "name"):
                    candidate = item.get(key)
                    if isinstance(candidate, str) and candidate:
                        path = candidate
                        break
            if path and path not in files:
                files.append(schema.redact_text(path))
            if len(files) >= limit:
                break
    return files


def _pr_id(repo_key: str, number: Any) -> str:
    return f"{repo_key}#{number}"


def _fs_realpath(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return os.path.realpath(os.path.expanduser(text))


def _worktree_main_path(candidate_path: str) -> str:
    git_entry = Path(candidate_path) / ".git"
    try:
        if not git_entry.is_file():
            return ""
        text = git_entry.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not text.startswith("gitdir:"):
        return ""
    target = Path(text[len("gitdir:") :].strip())
    if not target.is_absolute():
        target = Path(candidate_path) / target
    gitdir = Path(os.path.realpath(str(target)))
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return str(gitdir.parent.parent.parent)
    return ""


def _checkout_maps(
    tables: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, str], list[str]]:
    by_path: dict[str, str] = {}
    for row in tables.get("repo_checkouts") or []:
        repo_key = (
            schema.normalize_repo_key(str(row.get("repo_key") or ""))
            or str(row.get("repo_key") or "").strip()
        )
        path = _fs_realpath(row.get("repo_path"))
        if repo_key and path:
            by_path[path] = repo_key
    paths = sorted(by_path, key=len, reverse=True)
    return by_path, paths


def _resolve_checkout_key(
    value: Any,
    by_path: dict[str, str],
    paths: list[str],
    cache: dict[str, str] | None = None,
) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if cache is not None and text in cache:
        return cache[text]
    expanded = os.path.expanduser(text)
    if not os.path.isabs(expanded):
        if cache is not None:
            cache[text] = ""
        return ""
    candidate = _fs_realpath(expanded)
    result = ""
    if candidate:
        if candidate in by_path:
            result = by_path[candidate]
        else:
            main_path = _worktree_main_path(candidate)
            if main_path and main_path in by_path:
                result = by_path[main_path]
            else:
                for checkout_path in paths:
                    if candidate == checkout_path or candidate.startswith(checkout_path + os.sep):
                        result = by_path[checkout_path]
                        break
    if cache is not None:
        cache[text] = result
    return result


def _build_tasks(
    conn: sqlite3.Connection,
    tables: dict[str, list[dict[str, Any]]],
    since_dt: datetime,
    until_dt: datetime,
    candidates: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    rework_pr_keys: set[str] = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        if candidate.get("kind") in ("post_merge_fix_72h", "rework_label_episode"):
            for evidence in candidate.get("evidence_ids") or []:
                if isinstance(evidence, str) and evidence.startswith("pr:"):
                    rework_pr_keys.add(evidence[3:])

    asks = [
        row
        for row in tables["hd_events"]
        if str(row.get("event") or "").strip().lower() == "ask"
        and _in_window(row.get("ts"), since_dt, until_dt)
    ]

    def _lead_session_in_report_window(row: dict[str, Any]) -> bool:
        if _in_window(row.get("started_at"), since_dt, until_dt) or _in_window(
            row.get("ended_at"), since_dt, until_dt
        ):
            return True
        started = parse_ts(row.get("started_at"))
        ended = parse_ts(row.get("ended_at"))
        return (
            started is not None and ended is not None and started < until_dt and ended >= since_dt
        )

    lead_sessions = [
        row
        for row in tables["lead_sessions"]
        if str(row.get("role") or "").strip() == "lead" and _lead_session_in_report_window(row)
    ]
    checkout_by_path, checkout_paths = _checkout_maps(tables)
    checkout_cache: dict[str, str] = {}

    asks_by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in asks:
        row_repo = schema.normalize_repo_key(str(row.get("repo_key") or "")) or str(
            row.get("repo_key") or ""
        )
        row_raw = _raw_of(row)
        resolved = ""
        for path_candidate in (
            row.get("repo_root"),
            row_raw.get("repo_root"),
            row_raw.get("project"),
            row_raw.get("cwd"),
        ):
            if isinstance(path_candidate, str) and path_candidate.strip():
                resolved = _resolve_checkout_key(
                    path_candidate, checkout_by_path, checkout_paths, checkout_cache
                )
                if resolved:
                    break
        keys = {k for k in (row_repo, resolved) if k}
        for key in keys:
            asks_by_repo[key].append(row)

    leads_by_repo: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in lead_sessions:
        if str(row.get("role") or "").strip() != "lead":
            continue
        row_repo = schema.normalize_repo_key(str(row.get("repo_key") or "")) or str(
            row.get("repo_key") or ""
        )
        resolved = ""
        for path_candidate in (row.get("cwd"), row.get("project")):
            if isinstance(path_candidate, str) and path_candidate.strip():
                resolved = _resolve_checkout_key(
                    path_candidate, checkout_by_path, checkout_paths, checkout_cache
                )
                if resolved:
                    break
        keys = {k for k in (row_repo, resolved) if k}
        for key in keys:
            leads_by_repo[key].append(row)

    def linked_for(
        repo_key: str, head_ref: str = "", window_start: str = "", window_end: str = ""
    ) -> tuple[list[str], list[str], int]:
        normalized = schema.normalize_repo_key(repo_key) or repo_key
        base_rows = list(asks_by_repo.get(normalized, [])) if normalized else list(asks)
        window_start_dt = parse_ts(window_start) or parse_ts(window_end)
        window_end_dt = parse_ts(window_end) or parse_ts(window_start)
        window_lo = window_start_dt - timedelta(hours=24) if window_start_dt is not None else None
        window_hi = window_end_dt + timedelta(hours=24) if window_end_dt is not None else None
        if window_lo is not None or window_hi is not None:
            window_rows: list[dict[str, Any]] = []
            for row in base_rows:
                moment = parse_ts(row.get("ts"))
                if moment is None:
                    continue
                if window_lo is not None and moment < window_lo:
                    continue
                if window_hi is not None and moment > window_hi:
                    continue
                window_rows.append(row)
            if window_rows:
                if head_ref:
                    branch_rows = [
                        row for row in window_rows if str(row.get("branch") or "") == head_ref
                    ]
                    matched_rows = branch_rows if branch_rows else window_rows
                else:
                    matched_rows = window_rows
            else:
                matched_rows = base_rows
        elif head_ref:
            branch_rows = [row for row in base_rows if str(row.get("branch") or "") == head_ref]
            matched_rows = branch_rows if branch_rows else base_rows
        else:
            matched_rows = base_rows
        matched_rows.sort(key=lambda r: (format_ts(r.get("ts")), str(r.get("event_id") or "")))
        matched_count = len(matched_rows)
        hd_ids: list[str] = []
        lead_ids: list[str] = []
        for row in matched_rows:
            if len(hd_ids) >= 5 and len(lead_ids) >= 5:
                break
            event_id = str(row.get("event_id") or "")
            if event_id and event_id not in hd_ids and len(hd_ids) < 5:
                hd_ids.append(event_id)
            lead_session = str(row.get("lead_session") or "")
            if lead_session and lead_session not in lead_ids and len(lead_ids) < 5:
                lead_ids.append(lead_session)
        if not lead_ids:
            candidate_leads = leads_by_repo.get(normalized, []) if normalized else lead_sessions
            if window_lo is not None or window_hi is not None:
                window_leads: list[dict[str, Any]] = []
                for row in candidate_leads:
                    started = parse_ts(row.get("started_at"))
                    ended = parse_ts(row.get("ended_at")) or started
                    if started is None and ended is None:
                        continue
                    if window_hi is not None and started is not None and started > window_hi:
                        continue
                    if window_lo is not None and ended is not None and ended < window_lo:
                        continue
                    window_leads.append(row)
                if window_leads:
                    candidate_leads = window_leads
            for row in candidate_leads:
                session_id = str(row.get("session_id") or "")
                if session_id and session_id not in lead_ids and len(lead_ids) < 5:
                    lead_ids.append(session_id)
        return hd_ids, lead_ids, matched_count

    prs_by_key: dict[str, dict[str, Any]] = {}
    for pr_row_all in tables["gh_prs"]:
        prs_by_key[
            _pr_id(str(pr_row_all.get("repo_key") or ""), _as_int(pr_row_all.get("number")))
        ] = pr_row_all
    tasks: list[dict[str, Any]] = []
    seen_pr_numbers: set[tuple[str, str]] = set()
    pr_rows = sorted(
        tables["gh_prs"],
        key=lambda r: (
            str(r.get("merged_at") or r.get("closed_at") or r.get("created_at") or ""),
            str(r.get("repo_key") or ""),
            _as_int(r.get("number")),
        ),
    )
    for row in pr_rows:
        task_ts_candidates = [row.get("merged_at"), row.get("closed_at"), row.get("created_at")]
        in_window = any(_in_window(value, since_dt, until_dt) for value in task_ts_candidates)
        if not in_window:
            continue
        repo_key = str(row.get("repo_key") or "")
        number = _as_int(row.get("number"))
        pr_key = _pr_id(repo_key, number)
        seen_pr_numbers.add((repo_key, pr_key))
        state = str(row.get("state") or "").strip().lower()
        merged_at = str(row.get("merged_at") or "")
        is_merged = state == "merged" or bool(merged_at)
        if is_merged:
            outcome = "implicit_rework" if pr_key in rework_pr_keys else "clean_merged"
        elif state == "closed" or (not state and row.get("closed_at")):
            outcome = "closed_unmerged"
        else:
            outcome = "open"
        hd_ids, lead_ids, hd_matched = linked_for(
            repo_key,
            str(row.get("head_ref") or ""),
            str(row.get("created_at") or ""),
            merged_at or str(row.get("closed_at") or row.get("created_at") or ""),
        )
        files = _changed_files(row.get("changed_files_json"))[:10]
        task: dict[str, Any] = {
            "repo_key": repo_key,
            "issue_ids": _issue_ids(row.get("closing_issues_json")),
            "pr_id": pr_key,
            "pr_number": number,
            "number": number,
            "merge_commit_sha": str(row.get("merge_commit_sha") or ""),
            "changed_files": files,
            "hd_event_ids": hd_ids if hd_ids else ["unknown"],
            "hd_event_id": hd_ids[0] if hd_ids else "unknown",
            "hd_event_count": hd_matched,
            "lead_session_ids": lead_ids if lead_ids else ["unknown"],
            "lead_session_id": lead_ids[0] if lead_ids else "unknown",
            "outcome": outcome,
            "state": state,
            "title": _bounded_text(row.get("title")),
            "merged_at": merged_at,
            "closed_at": str(row.get("closed_at") or ""),
            "created_at": str(row.get("created_at") or ""),
            "ts": merged_at or str(row.get("closed_at") or row.get("created_at") or ""),
        }
        tasks.append(task)

    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        evidence = [
            str(item) for item in (candidate.get("evidence_ids") or []) if isinstance(item, str)
        ]
        candidate_repo = str(candidate.get("repo_key") or "")
        linked_pr = next((item[3:] for item in evidence if item.startswith("pr:")), "")
        if linked_pr and (candidate_repo, linked_pr) in seen_pr_numbers:
            continue
        issue_ids: list[Any] = []
        commit_shas: list[str] = []
        for item in evidence:
            if item.startswith("issue:"):
                ref = item[6:]
                tail = ref.rsplit("#", 1)[-1]
                if tail.isdigit():
                    issue_ids.append(int(tail))
                elif ref not in issue_ids:
                    issue_ids.append(ref)
            elif item.startswith("commit:"):
                commit_shas.append(item[7:])
        if linked_pr:
            pr_ref = linked_pr
            repo_part = candidate_repo or pr_ref.rsplit("#", 1)[0]
            number_part = pr_ref.rsplit("#", 1)[-1]
            number_value = int(number_part) if number_part.isdigit() else 0
            task_id = pr_ref
        elif commit_shas:
            repo_part = candidate_repo
            number_value = 0
            task_id = f"commit:{commit_shas[0]}"
        elif issue_ids:
            repo_part = candidate_repo
            number_value = 0
            task_id = f"issue:{repo_part}#{issue_ids[0]}"
        else:
            continue
        dedupe_key = (repo_part, task_id)
        if dedupe_key in seen_pr_numbers:
            continue
        seen_pr_numbers.add(dedupe_key)
        pr_row = prs_by_key.get(linked_pr) if linked_pr else None
        cand_issue_ids = list(issue_ids)
        cand_files: list[str] = []
        cand_sha = ""
        cand_title = _bounded_text(candidate.get("summary"))
        cand_state = ""
        cand_merged_at = ""
        cand_closed_at = ""
        cand_created_at = ""
        if pr_row is not None:
            cand_sha = str(pr_row.get("merge_commit_sha") or "")
            cand_files = _changed_files(pr_row.get("changed_files_json"))[:10]
            for issue_id in _issue_ids(pr_row.get("closing_issues_json")):
                if issue_id not in cand_issue_ids:
                    cand_issue_ids.append(issue_id)
            pr_title = _bounded_text(pr_row.get("title"))
            if pr_title:
                cand_title = pr_title
            cand_state = str(pr_row.get("state") or "").strip().lower()
            cand_merged_at = str(pr_row.get("merged_at") or "")
            cand_closed_at = str(pr_row.get("closed_at") or "")
            cand_created_at = str(pr_row.get("created_at") or "")
        if pr_row is not None:
            hd_ids, lead_ids, hd_matched = linked_for(
                repo_part,
                "",
                cand_created_at,
                cand_merged_at or cand_closed_at or cand_created_at,
            )
        else:
            hd_ids, lead_ids, hd_matched = linked_for(repo_part)
        tasks.append(
            {
                "repo_key": repo_part,
                "issue_ids": cand_issue_ids,
                "pr_id": task_id,
                "pr_number": number_value,
                "number": number_value,
                "merge_commit_sha": cand_sha,
                "changed_files": cand_files,
                "commit_shas": commit_shas,
                "hd_event_ids": hd_ids if hd_ids else ["unknown"],
                "hd_event_id": hd_ids[0] if hd_ids else "unknown",
                "hd_event_count": hd_matched,
                "lead_session_ids": lead_ids if lead_ids else ["unknown"],
                "lead_session_id": lead_ids[0] if lead_ids else "unknown",
                "outcome": "implicit_rework",
                "state": cand_state,
                "title": cand_title,
                "merged_at": cand_merged_at,
                "closed_at": cand_closed_at,
                "created_at": cand_created_at,
                "ts": str(candidate.get("ts") or ""),
                "kind": str(candidate.get("kind") or ""),
            }
        )
    outcome_rank = {"implicit_rework": 0, "closed_unmerged": 1, "open": 2}
    non_clean = [item for item in tasks if item.get("outcome") != "clean_merged"]
    clean = [item for item in tasks if item.get("outcome") == "clean_merged"]
    non_clean.sort(
        key=lambda item: (
            outcome_rank.get(str(item.get("outcome") or ""), 3),
            str(item.get("ts") or ""),
            str(item.get("repo_key") or ""),
            str(item.get("pr_id") or ""),
        )
    )
    clean.sort(
        key=lambda item: (
            str(item.get("ts") or ""),
            str(item.get("repo_key") or ""),
            str(item.get("pr_id") or ""),
        ),
        reverse=True,
    )
    return non_clean + clean


def _packet_size(packet: dict[str, Any]) -> int:
    return len(json.dumps(packet).encode("utf-8"))


def _compact_packet_size(packet: dict[str, Any]) -> int:
    return len(
        json.dumps(packet, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
            "utf-8"
        )
    )


def _dedupe_packet_report(report_copy: Any) -> None:
    if not isinstance(report_copy, dict):
        return
    comparison = report_copy.get("comparison")
    if isinstance(comparison, dict):
        comparison.pop("prev_report", None)
        comparison.pop("prev_retro_applied", None)
        comparison.pop("retired_applied", None)
    report_copy.pop("prev_report", None)
    report_copy.pop("prior_retro_applied", None)
    report_copy.pop("prev_retro_applied", None)


def build_packet(
    store: Any,
    report: dict[str, Any],
    since: Any,
    until: Any,
    *,
    max_bytes: int = 262144,
) -> dict[str, Any]:
    conn = _conn_of(store)
    since_dt, until_dt, _as_of_dt = _resolve_window(since, until, report.get("as_of"))
    tables = _all_tables(conn)
    by_key, by_id = _session_maps(tables["lead_sessions"])

    try:
        raw_candidates = git_gh.find_implicit_rework_candidates(
            conn, format_ts(since_dt), format_ts(until_dt)
        )
    except Exception:  # noqa: BLE001 - packet must still build
        raw_candidates = []
    candidates: list[dict[str, Any]] = []
    for candidate in raw_candidates if isinstance(raw_candidates, list) else []:
        if isinstance(candidate, dict):
            candidates.append(
                {
                    "kind": str(candidate.get("kind") or ""),
                    "repo_key": str(candidate.get("repo_key") or ""),
                    "summary": _bounded_text(candidate.get("summary")),
                    "ts": str(candidate.get("ts") or ""),
                    "evidence_ids": [
                        str(item)
                        for item in (candidate.get("evidence_ids") or [])
                        if isinstance(item, str)
                    ],
                }
            )
    candidates.sort(
        key=lambda item: (
            str(item.get("ts") or ""),
            str(item.get("repo_key") or ""),
            str(item.get("kind") or ""),
            ",".join(item.get("evidence_ids") or []),
        )
    )

    tasks = _build_tasks(conn, tables, since_dt, until_dt, candidates)

    excerpts: list[dict[str, Any]] = []
    for row in tables["lead_turns"]:
        if not _in_window(row.get("ts"), since_dt, until_dt):
            continue
        if _as_int(row.get("is_gate_feedback")):
            continue
        role = str(row.get("role") or "").strip().lower()
        if role in ("hd_worker", "nested", "smoke"):
            continue
        if role and role not in ("user", "human"):
            continue
        session = by_key.get(
            (
                str(row.get("host") or ""),
                str(row.get("harness") or ""),
                str(row.get("session_id") or ""),
            )
        ) or by_id.get(str(row.get("session_id") or ""))
        if session is not None and str(session.get("role") or "") in (
            "hd_worker",
            "nested",
            "smoke",
        ):
            continue
        text = _bounded_text(row.get("excerpt"))
        excerpts.append(
            {
                "host": str(row.get("host") or ""),
                "harness": str(row.get("harness") or ""),
                "session_id": str(row.get("session_id") or ""),
                "turn_id": str(row.get("turn_id") or ""),
                "ts": format_ts(row.get("ts")),
                "repo_key": str(row.get("repo_key") or ""),
                "excerpt": text,
                "text": text,
            }
        )
    excerpts.sort(
        key=lambda item: (
            str(item.get("ts") or ""),
            str(item.get("session_id") or ""),
            str(item.get("turn_id") or ""),
        )
    )

    notes: list[dict[str, Any]] = []
    friction: list[dict[str, Any]] = []
    anomalies: list[dict[str, Any]] = []
    for row in tables["hd_events"]:
        if not _in_window(row.get("ts"), since_dt, until_dt):
            continue
        event_name = str(row.get("event") or "").strip().lower()
        raw = _raw_of(row)
        text = str(row.get("text") or "")
        if not text:
            for key in ("text", "note", "friction"):
                raw_value = raw.get(key)
                if isinstance(raw_value, str) and raw_value:
                    text = raw_value
                    break
                if isinstance(raw_value, dict):
                    inner = raw_value.get("text")
                    if isinstance(inner, str) and inner:
                        text = inner
                        break
        base: dict[str, Any] = {
            "host": str(row.get("host") or ""),
            "event_id": str(row.get("event_id") or ""),
            "ts": format_ts(row.get("ts")),
            "repo_key": str(row.get("repo_key") or ""),
            "kind": str(row.get("kind") or raw.get("kind") or ""),
            "lead_session": str(row.get("lead_session") or ""),
            "ask_id": str(row.get("ask_id") or raw.get("ask_id") or ""),
            "text": _bounded_text(text),
        }
        if event_name == "note":
            notes.append(base)
        elif event_name == "friction":
            friction.append(base)
        elif event_name == "ask":
            reasons: list[str] = []
            rounds, _causes = _autofix_details(raw)
            if rounds > 0:
                reasons.append("autofix")
            outcome = _outcome_of(row, raw)
            if outcome == "provider_error":
                reasons.append("provider_error")
            if _truthy(raw.get("check_timed_out")):
                reasons.append("check_timed_out")
            if reasons:
                anomaly = dict(base)
                anomaly["types"] = reasons
                anomaly["type"] = reasons[0]
                anomaly["kind"] = reasons[0]
                anomaly["outcome"] = outcome
                anomaly["model"] = str(row.get("model") or raw.get("model") or "")
                anomaly["role"] = str(row.get("role") or raw.get("role") or "")
                anomaly["summary"] = f"{','.join(reasons)} ask {base['event_id']}".strip()
                anomalies.append(anomaly)
    notes.sort(key=lambda item: (str(item.get("ts") or ""), str(item.get("event_id") or "")))
    friction.sort(key=lambda item: (str(item.get("ts") or ""), str(item.get("event_id") or "")))
    anomalies.sort(key=lambda item: (str(item.get("ts") or ""), str(item.get("event_id") or "")))

    high_compaction: list[dict[str, Any]] = []
    for row in tables["lead_sessions"]:
        compactions = _as_int(row.get("compactions"))
        in_window = _in_window(row.get("started_at"), since_dt, until_dt) or _in_window(
            row.get("ended_at"), since_dt, until_dt
        )
        if compactions >= 5 and in_window:
            high_compaction.append(
                {
                    "host": str(row.get("host") or ""),
                    "harness": str(row.get("harness") or ""),
                    "session_id": str(row.get("session_id") or ""),
                    "event_id": str(row.get("session_id") or ""),
                    "ts": format_ts(row.get("started_at") or row.get("ended_at")),
                    "repo_key": str(row.get("repo_key") or ""),
                    "kind": "high_compaction",
                    "type": "high_compaction",
                    "types": ["high_compaction"],
                    "compactions": compactions,
                    "role": str(row.get("role") or ""),
                    "model": "",
                    "summary": f"high-compaction session {row.get('session_id') or ''}",
                    "text": "",
                }
            )
    high_compaction.sort(
        key=lambda item: (
            -int(item.get("compactions") or 0),
            str(item.get("session_id") or ""),
        )
    )
    anomalies.extend(high_compaction)

    report_copy = copy.deepcopy(report)
    _dedupe_packet_report(report_copy)
    packet: dict[str, Any] = {
        "since": format_ts(since_dt),
        "until": format_ts(until_dt),
        "as_of": str(report.get("as_of") or format_ts(_as_of_dt)),
        "report": report_copy,
        "tasks": tasks,
        "implicit_rework_candidates": candidates,
        "human_turn_excerpts": excerpts,
        "notes": notes,
        "friction": friction,
        "anomalies": anomalies,
        "truncated_counts": {},
    }
    truncated: dict[str, int] = {name: 0 for name in _PACKED_CATEGORIES}

    def _sync_truncated() -> None:
        packet["truncated_counts"] = {
            name: truncated[name] for name in _PACKED_CATEGORIES if truncated[name] > 0
        }

    def _over_budget() -> bool:
        return _packet_size(packet) > max_bytes

    packet["truncated_counts"] = {}
    if max_bytes and max_bytes > 0 and _over_budget():

        def _trim_to_floor(category: str, floor: int) -> None:
            items = packet.get(category)
            if not isinstance(items, list) or len(items) <= floor:
                return
            orig_items = list(items)
            orig_len = len(orig_items)
            base_truncated = truncated[category]
            packet[category] = orig_items[:floor]
            truncated[category] = base_truncated + (orig_len - floor)
            _sync_truncated()
            if _over_budget():
                return
            lo = floor
            hi = orig_len
            while hi - lo > 1:
                mid = (lo + hi) // 2
                packet[category] = orig_items[:mid]
                truncated[category] = base_truncated + (orig_len - mid)
                _sync_truncated()
                if _over_budget():
                    hi = mid
                else:
                    lo = mid
            packet[category] = orig_items[:lo]
            truncated[category] = base_truncated + (orig_len - lo)
            _sync_truncated()

        _trim_to_floor("human_turn_excerpts", _PHASE1_MAX_EXCERPTS)
        if _over_budget():
            _trim_to_floor("anomalies", _PHASE1_MAX_ANOMALIES)
        if _over_budget():
            current_tasks = packet.get("tasks")
            non_clean_count = 0
            if isinstance(current_tasks, list):
                for item in current_tasks:
                    if isinstance(item, dict) and item.get("outcome") != "clean_merged":
                        non_clean_count += 1
                    else:
                        break
            _trim_to_floor("tasks", non_clean_count + _PHASE1_MIN_CLEAN_TASKS)
        for category in reversed(_PACKED_CATEGORIES) if _over_budget() else []:
            if not _over_budget():
                break
            items = packet.get(category)
            if not isinstance(items, list) or not items:
                continue
            orig_items = list(items)
            orig_len = len(orig_items)
            base_truncated = truncated[category]
            packet[category] = []
            truncated[category] = base_truncated + orig_len
            _sync_truncated()
            if _over_budget():
                continue
            lo = 0
            hi = orig_len
            while hi - lo > 1:
                mid = (lo + hi) // 2
                packet[category] = orig_items[:mid]
                truncated[category] = base_truncated + (orig_len - mid)
                _sync_truncated()
                if _over_budget():
                    hi = mid
                else:
                    lo = mid
            packet[category] = orig_items[:lo]
            truncated[category] = base_truncated + (orig_len - lo)
            _sync_truncated()
        while _over_budget():
            dropped = False
            for category in reversed(_PACKED_CATEGORIES):
                remaining = packet.get(category)
                if isinstance(remaining, list) and remaining:
                    remaining.pop()
                    truncated[category] += 1
                    _sync_truncated()
                    dropped = True
                    break
            if not dropped:
                break
        if _compact_packet_size(packet) > max_bytes:
            raise ValueError(
                f"packet size {_compact_packet_size(packet)} exceeds max_bytes={max_bytes} "
                "after truncating variable lists"
            )
    _sync_truncated()
    return packet
