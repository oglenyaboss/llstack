from __future__ import annotations

import json
import os
import re
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import env as environment
from . import reply
from .config import FallbackEntry
from .transport import WorkerTransport

CONTEXT_FILES = ("AGENTS.override.md", "AGENTS.md", "AGENTS.MD", "CLAUDE.md", "CLAUDE.MD")
MODEL_SUFFIX = re.compile(r"(.+):(?:off|minimal|low|medium|high|xhigh|max)")
CONTEXT_USAGE_KEYS = ("input", "cacheRead", "cacheWrite")
_PATH_LISTS = ("scope", "changed", "outside")


def path(name: str, suffix: str) -> Path:
    return environment.run_dir() / f"{name}.{suffix}"


def _decode_line_list(data: bytes, errors: str) -> list[str]:
    if data.startswith(b"\x00"):
        body = data[1:]
        if not body:
            return []
        parts = body.split(b"\x00")
        if parts and parts[-1] == b"":
            parts.pop()
        return [part.decode("utf-8", errors) for part in parts]
    text = data.decode("utf-8", errors)
    if not text:
        return []
    core = text[:-1] if text.endswith("\n") else text
    if not core:
        return []
    return core.split("\n")


def _encode_line_list(values: Iterable[str]) -> bytes:
    items = list(values)
    if any("\n" in value for value in items):
        return b"\x00" + b"".join(
            value.encode("utf-8", "surrogateescape") + b"\x00" for value in items
        )
    return "".join(f"{value}\n" for value in items).encode("utf-8", "surrogateescape")


def read(name: str, suffix: str, default: str = "") -> str:
    try:
        target = path(name, suffix)
        if suffix in _PATH_LISTS:
            return "\n".join(_decode_line_list(target.read_bytes(), "surrogateescape"))
        return target.read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return default


def write(name: str, suffix: str, value: str) -> None:
    path(name, suffix).write_text(value + "\n", encoding="utf-8")


def write_raw(name: str, suffix: str, value: str) -> None:
    path(name, suffix).write_text(value, encoding="utf-8")


def read_lines(name: str, suffix: str) -> list[str]:
    try:
        data = path(name, suffix).read_bytes()
    except OSError:
        return []
    return _decode_line_list(data, "surrogateescape")


def write_lines(name: str, suffix: str, values: Iterable[str]) -> None:
    path(name, suffix).write_bytes(_encode_line_list(values))


def remove(name: str, suffix: str) -> None:
    path(name, suffix).unlink(missing_ok=True)


def exists(name: str, suffix: str) -> bool:
    return path(name, suffix).is_file()


def _atomic_write(target: Path, value: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(value, encoding="utf-8")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def result_path(ask_id: str) -> Path:
    return environment.run_dir() / "results" / f"{ask_id}.json"


def write_last_result(name: str, ask_id: str) -> None:
    _atomic_write(environment.run_dir() / f"{name}.last-result", f"{ask_id}\n")


def write_result(name: str, ask_id: str, payload: Mapping[str, Any]) -> None:
    encoded = json.dumps(dict(payload), ensure_ascii=False, separators=(",", ":")) + "\n"
    _atomic_write(result_path(ask_id), encoded)
    write_last_result(name, ask_id)


def read_last_result(name: str) -> str:
    try:
        return (environment.run_dir() / f"{name}.last-result").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return ""


def _int(value: str) -> int | None:
    return int(value) if value.strip().isdigit() else None


def _error_lines(name: str, suffix: str) -> list[str]:
    value = read(name, suffix)
    if not value:
        return []
    try:
        parsed: Any = json.loads(value)
    except json.JSONDecodeError:
        return value.splitlines()
    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
        return list(parsed)
    return value.splitlines()


def _write_error_lines(name: str, suffix: str, values: Iterable[str]) -> None:
    items = list(values)
    if items:
        encoded = json.dumps(items, separators=(",", ":"), ensure_ascii=False)
        write_raw(name, suffix, encoded + "\n")
    else:
        remove(name, suffix)


def read_kind(name: str) -> str:
    return read(name, "agent", "pi")


def read_model(name: str) -> str:
    return read(name, "model", f"{read_kind(name)} default")


def read_cwd(name: str) -> str:
    return read(name, "cwd", os.getcwd())


def read_role(name: str) -> str:
    return read(name, "role")


def read_epic(name: str) -> str:
    return read(name, "epic")


def read_issue(name: str) -> str:
    return read(name, "issue")


def read_slot(name: str) -> str:
    return read(name, "slot", read_role(name))


def read_thinking(name: str) -> str:
    return read(name, "thinking")


def read_fallback(name: str) -> str:
    return read(name, "fallback", "[]")


def read_out(name: str) -> str:
    return read(name, "out")


def read_check(name: str) -> str:
    return read(name, "check")


def read_scope(name: str) -> list[str]:
    return read_lines(name, "scope")


def read_base(name: str) -> str:
    return read(name, "base")


def read_head(name: str) -> str:
    return read(name, "head")


def read_ask_start(name: str) -> int | None:
    return _int(read(name, "ask-start"))


def read_ask_end(name: str) -> int | None:
    return _int(read(name, "ask-end"))


def read_submit_ts(name: str) -> int | None:
    return _int(read(name, "submit-ts"))


def read_turn_start(name: str) -> int | None:
    return _int(read(name, "turn-start"))


def read_reply_ts(name: str) -> int | None:
    return _int(read(name, "reply-ts"))


def read_model_s(name: str) -> int:
    return _int(read(name, "model-s")) or 0


def read_gates_s(name: str) -> int:
    return _int(read(name, "gates-s")) or 0


def read_provider_errors(name: str) -> list[str]:
    return _error_lines(name, "provider-errors")


def read_archived_provider_errors(name: str) -> list[str]:
    return _error_lines(name, "archived-provider-errors")


def read_tried(name: str) -> list[str]:
    return read_lines(name, "tried")


def read_tried_errors(name: str) -> list[str]:
    return read_lines(name, "tried-errors")


def read_autofix(name: str) -> int:
    return _int(read(name, "autofix")) or 0


def read_failed_streak_state(name: str) -> tuple[int, str]:
    lines = read(name, "failed-streak").splitlines()
    if not lines:
        return 0, ""
    return _int(lines[0]) or 0, lines[1] if len(lines) > 1 else ""


def read_failed_streak(name: str) -> int:
    return read_failed_streak_state(name)[0]


def read_review_id(name: str) -> str:
    return read(name, "review-id")


def read_session(name: str) -> str:
    return read(name, "session")


def read_turn_id(name: str) -> int | None:
    return _int(read(name, "turn-id"))


def read_reply_text(name: str) -> str:
    return read(name, "reply-text")


def read_pending(name: str) -> dict[str, Any] | None:
    kind = read(name, "pending-kind")
    if not kind:
        return None
    try:
        data: Any = json.loads(read(name, "pending-data", "{}"))
    except json.JSONDecodeError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    return {
        "kind": kind,
        "message": read(name, "pending-prompt"),
        "data": {str(key): value for key, value in data.items()},
    }


def read_concurrent(name: str) -> list[str]:
    return read_lines(name, "concurrent")


def read_claims(name: str) -> str:
    return read(name, "claims")


def read_mark(name: str) -> tuple[str, int] | None:
    mark = reply.read_mark_file(path(name, "mark"))
    if mark is None:
        return None
    lines = read_lines(name, "mark")
    if len(lines) == 2 and _int(lines[1]) is not None:
        return mark
    if len(lines) == 1 and reply.LEGACY_MARK.fullmatch(lines[0]):
        return mark
    return None


def brief_validated(name: str) -> bool:
    return exists(name, "brief-validated")


def retried(name: str) -> bool:
    return exists(name, "retried")


def red_skip(name: str) -> bool:
    return exists(name, "red-skip")


def read_red_cmd(name: str) -> str:
    return read(name, "red-cmd")


def write_role(name: str, role: str) -> None:
    write(name, "role", role)


def write_epic(name: str, epic: str) -> None:
    write(name, "epic", epic)


def write_issue(name: str, issue: str) -> None:
    write(name, "issue", issue)


def write_slot(name: str, slot: str) -> None:
    write(name, "slot", slot)


def write_kind(name: str, kind: str) -> None:
    write(name, "agent", kind)


def write_model(name: str, model: str | None) -> None:
    if model:
        write(name, "model", model)
    else:
        remove(name, "model")


def write_thinking(name: str, thinking: str) -> None:
    write(name, "thinking", thinking)


def write_fallback(name: str, fallback: Sequence[FallbackEntry]) -> None:
    payload = [
        {"harness": entry.harness, "model": entry.model, "thinking": entry.thinking}
        for entry in fallback
    ]
    write(name, "fallback", json.dumps(payload, separators=(",", ":")))


def write_cwd(name: str, cwd: str) -> None:
    write(name, "cwd", cwd)


def write_out(name: str, out: str) -> None:
    write(name, "out", out)


def write_check(name: str, check: str) -> None:
    write_raw(name, "check", check)


def write_scope(name: str, files: Iterable[str]) -> None:
    write_lines(name, "scope", files)


def write_base(name: str, tree: str) -> None:
    if tree:
        write(name, "base", tree)
    else:
        remove(name, "base")


def write_mark(name: str, session: str, offset: int) -> None:
    write_raw(name, "mark", f"{session}\n{offset}\n")


def write_head(name: str, head: str | None) -> None:
    if head:
        write(name, "head", head)
    else:
        remove(name, "head")


def write_ask_start(name: str, started: int) -> None:
    write(name, "ask-start", str(started))


def write_ask_end(name: str, ended: int) -> None:
    write(name, "ask-end", str(ended))


def write_submit_ts(name: str, started: int) -> None:
    write(name, "submit-ts", str(started))


def write_turn_start(name: str, started: int) -> None:
    write(name, "turn-start", str(started))


def write_reply_ts(name: str, replied: int) -> None:
    write(name, "reply-ts", str(replied))


def write_model_s(name: str, seconds: int) -> None:
    write(name, "model-s", str(seconds))


def write_gates_s(name: str, seconds: int) -> None:
    write(name, "gates-s", str(seconds))


def read_ask_id(name: str) -> str:
    return read(name, "ask-id").strip()


def write_ask_id(name: str, ask_id: str) -> None:
    write(name, "ask-id", ask_id)


def _counter(name: str, suffix: str) -> int:
    value = read(name, suffix).strip()
    return int(value) if value.isdigit() else 0


def _set_counter(name: str, suffix: str, value: int) -> None:
    write(name, suffix, str(value))


def add_counter(name: str, suffix: str, delta: int) -> int:
    value = _counter(name, suffix) + delta
    _set_counter(name, suffix, value)
    return value


def read_wait_timeouts(name: str) -> int:
    return _counter(name, "wait-timeouts")


def increment_wait_timeouts(name: str, expected_ask_id: str | None = None) -> int:
    if exists(name, "ask-end"):
        return _counter(name, "wait-timeouts")
    if expected_ask_id and read_ask_id(name) != expected_ask_id:
        return _counter(name, "wait-timeouts")
    return add_counter(name, "wait-timeouts", 1)


def write_pending_wait_timeout(name: str, ask_id: str) -> None:
    path(name, f"pending-timeout.{ask_id}.{uuid.uuid4().hex}").touch()


def drain_pending_wait_timeouts(name: str, run_dir: str | Path | None = None) -> int:
    directory = Path(run_dir) if run_dir is not None else environment.run_dir()
    prefix = f"{name}.pending-timeout."
    try:
        current = (directory / f"{name}.ask-id").read_text(encoding="utf-8").strip()
    except OSError:
        current = ""
    ended = (directory / f"{name}.ask-end").is_file()
    count = 0
    for marker in sorted(directory.glob(f"{prefix}*")):
        if not marker.is_file():
            continue
        marker_ask_id = marker.name[len(prefix) :].split(".", 1)[0]
        try:
            marker.unlink()
        except FileNotFoundError:
            continue
        if current and marker_ask_id == current and not ended:
            count += 1
    if count:
        counter_path = directory / f"{name}.wait-timeouts"
        try:
            existing = counter_path.read_text(encoding="utf-8").strip()
        except OSError:
            existing = ""
        value = int(existing) if existing.isdigit() else 0
        counter_path.write_text(f"{value + count}\n", encoding="utf-8")
    return count


def read_blocked_ui_count(name: str) -> int:
    return _counter(name, "blocked-ui-count")


def increment_blocked_ui_count(name: str, turn_key: str) -> int:
    if read(name, "blocked-turn").strip() == turn_key:
        return _counter(name, "blocked-ui-count")
    write(name, "blocked-turn", turn_key)
    return add_counter(name, "blocked-ui-count", 1)


def _counted_turns(name: str) -> list[str]:
    try:
        parsed: Any = json.loads(read(name, "counted-turns") or "[]")
    except json.JSONDecodeError:
        parsed = []
    if isinstance(parsed, list):
        keys = [str(item) for item in parsed if isinstance(item, str)]
        if keys:
            return keys
    legacy = read(name, "counted-turn").strip()
    return [legacy] if legacy and exists(name, "counted-turn") else []


def add_turn_counters(
    name: str,
    turn_key: str,
    *,
    compaction_starts: int = 0,
    compaction_ends: int = 0,
    compaction_errors: int = 0,
    auto_retries: int = 0,
) -> bool:
    counted = _counted_turns(name)
    if turn_key in counted:
        return False
    add_counter(name, "compaction-starts", compaction_starts)
    add_counter(name, "compaction-ends", compaction_ends)
    add_counter(name, "compaction-errors", compaction_errors)
    add_counter(name, "auto-retries", auto_retries)
    counted.append(turn_key)
    write_raw(name, "counted-turns", json.dumps(counted, separators=(",", ":")) + "\n")
    write(name, "counted-turn", turn_key)
    return True


def ask_retried(name: str) -> bool:
    return exists(name, "ask-retried")


def touch_ask_retried(name: str) -> None:
    path(name, "ask-retried").touch()


def read_gate_timings(name: str) -> dict[str, int | None]:
    timings: dict[str, int | None] = {
        "check_s": None,
        "scope_s": None,
        "claims_s": None,
        "red_s": None,
    }
    try:
        parsed: Any = json.loads(read(name, "gate-timings") or "{}")
    except json.JSONDecodeError:
        return timings
    if isinstance(parsed, dict):
        for key in timings:
            value = parsed.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                timings[key] = value
    return timings


def set_gate_timing(name: str, key: str, seconds: int) -> None:
    timings = read_gate_timings(name)
    value = max(0, seconds)
    if key == "check_s" and exists(name, "check-timeout-pending"):
        value += timings[key] or 0
    timings[key] = value
    write_raw(name, "gate-timings", json.dumps(timings, separators=(",", ":")) + "\n")


def read_autofix_history(name: str) -> list[dict[str, Any]]:
    try:
        parsed: Any = json.loads(read(name, "autofix-history") or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    return []


def append_autofix_history(name: str, round_no: int, causes: Iterable[str]) -> None:
    history = read_autofix_history(name)
    history.append({"round": round_no, "causes": [str(cause) for cause in causes]})
    write_raw(name, "autofix-history", json.dumps(history, separators=(",", ":")) + "\n")


def check_timed_out(name: str) -> bool:
    return exists(name, "check-timed-out")


def write_check_timed_out(name: str) -> None:
    path(name, "check-timed-out").touch()


def final_check_timed_out(name: str) -> bool:
    return exists(name, "check-timed-out-final")


def write_final_check_timed_out(name: str, timed_out: bool) -> None:
    if timed_out:
        path(name, "check-timed-out-final").touch()
    else:
        remove(name, "check-timed-out-final")


def write_check_timeout_pending(name: str) -> None:
    path(name, "check-timeout-pending").touch()


def scope_failed(name: str) -> bool:
    return exists(name, "scope-failed")


def write_scope_failed(name: str) -> None:
    path(name, "scope-failed").touch()


def read_base_diverged(name: str) -> bool:
    return exists(name, "base-diverged")


def write_base_diverged(name: str) -> None:
    path(name, "base-diverged").touch()


def read_red_skip_reason(name: str) -> str | None:
    reason = read(name, "red-skip-reason").strip()
    if reason:
        return reason
    if exists(name, "red-skip"):
        return "skip"
    return None


def write_red_skip_reason(name: str, reason: str | None) -> None:
    if reason:
        write(name, "red-skip-reason", reason)
    else:
        remove(name, "red-skip-reason")


def read_attempts(name: str) -> list[dict[str, Any]]:
    try:
        parsed: Any = json.loads(read(name, "attempts") or "[]")
    except json.JSONDecodeError:
        return []
    if isinstance(parsed, list):
        attempts: list[dict[str, Any]] = []
        for item in parsed:
            if isinstance(item, dict):
                attempts.append({str(key): value for key, value in item.items()})
        return attempts
    return []


TELEMETRY_SUFFIXES = (
    "wait-timeouts",
    "blocked-ui-count",
    "blocked-turn",
    "compaction-starts",
    "compaction-ends",
    "compaction-errors",
    "auto-retries",
    "counted-turn",
    "counted-turns",
    "ask-retried",
    "autofix-history",
    "gate-timings",
    "scope-failed",
    "base-diverged",
    "check-timed-out",
    "check-timed-out-final",
    "check-timeout-pending",
    "red-skip-reason",
    "attempts",
    "attempt-keys",
)


def clear_ask_telemetry(name: str) -> None:
    for suffix in TELEMETRY_SUFFIXES:
        remove(name, suffix)
    for marker in environment.run_dir().glob(f"{name}.pending-timeout.*"):
        marker.unlink(missing_ok=True)


def write_provider_errors(name: str, errors: Iterable[str]) -> list[str]:
    values = [reply.sanitize_provider_error(error) for error in errors]
    _write_error_lines(name, "provider-errors", values)
    return values


def append_archived_provider_errors(name: str, errors: Iterable[str]) -> list[str]:
    values = [
        *read_archived_provider_errors(name),
        *[reply.sanitize_provider_error(error) for error in errors],
    ]
    _write_error_lines(name, "archived-provider-errors", values)
    return values


def close_ask(name: str) -> None:
    if exists(name, "ask-start") and not exists(name, "ask-end"):
        write_ask_end(name, int(time.time()))


def touch_brief_validated(name: str) -> None:
    path(name, "brief-validated").touch()


def touch_retried(name: str) -> None:
    path(name, "retried").touch()


def set_red_skip(name: str, enabled: bool) -> None:
    if enabled:
        path(name, "red-skip").touch()
    else:
        remove(name, "red-skip")


def write_red_cmd(name: str, command: str) -> None:
    if command:
        write(name, "red-cmd", command)
    else:
        remove(name, "red-cmd")


def write_tried(name: str, models: Iterable[str]) -> None:
    write_lines(name, "tried", models)


def append_tried(name: str, model: str) -> None:
    with path(name, "tried").open("a", encoding="utf-8") as handle:
        handle.write(f"{model}\n")


def write_tried_errors(name: str, errors: Iterable[str]) -> None:
    write_lines(name, "tried-errors", errors)


def write_autofix(name: str, rounds: int) -> None:
    write(name, "autofix", str(rounds))


def write_failed_streak(name: str, count: int, marker: str = "") -> None:
    if count > 0:
        write(name, "failed-streak", f"{count}\n{marker}" if marker else str(count))
    else:
        remove(name, "failed-streak")


def write_review_id(name: str, review_id: str) -> None:
    write(name, "review-id", review_id)


def write_session(name: str, session: str) -> None:
    write(name, "session", session)


def write_turn_id(name: str, turn_id: int) -> None:
    write(name, "turn-id", str(turn_id))


def write_reply_text(name: str, text: str) -> None:
    write_raw(name, "reply-text", text)


def write_pending(name: str, kind: str, message: str, data: Mapping[str, Any]) -> None:
    write(name, "pending-kind", kind)
    write_raw(name, "pending-prompt", message)
    write(name, "pending-data", json.dumps(dict(data), separators=(",", ":")))


def clear_pending(name: str) -> None:
    remove(name, "pending-kind")
    remove(name, "pending-prompt")
    remove(name, "pending-data")


def write_concurrent(name: str, names: Sequence[str]) -> None:
    if names:
        write_lines(name, "concurrent", names)
    else:
        remove(name, "concurrent")


def write_claims(name: str, claims: str) -> None:
    write_raw(name, "claims", claims)


def write_critic_disposition(name: str, kind: str, reason: str) -> None:
    payload = json.dumps({"kind": kind, "reason": reason}, ensure_ascii=False)
    write(name, "critic-disposition", payload)


def read_critic_disposition(name: str) -> tuple[str, str] | None:
    if not exists(name, "critic-disposition"):
        return None
    value = read(name, "critic-disposition")
    try:
        parsed: Any = json.loads(value)
    except json.JSONDecodeError:
        lines = value.splitlines()
        if lines:
            return lines[0], "\n".join(lines[1:])
        return None
    if isinstance(parsed, dict):
        kind = parsed.get("kind")
        reason = parsed.get("reason")
        if isinstance(kind, str) and kind and isinstance(reason, str):
            return kind, reason
    return None


def clear_critic_disposition(name: str) -> None:
    remove(name, "critic-disposition")


def write_critic_state(name: str, value: str) -> None:
    path(name, "critic-state").write_bytes(value.encode("utf-8", "surrogateescape"))


def read_critic_state(name: str) -> str | None:
    target = path(name, "critic-state")
    if not target.is_file():
        return None
    return target.read_bytes().decode("utf-8", "surrogateescape")


def clear_critic_state(name: str) -> None:
    remove(name, "critic-state")
    remove(name, "critic-porcelain")


def tried_models(name: str) -> list[str]:
    return [*read_tried(name), read_model(name)]


def tried_text(name: str) -> str:
    return " → ".join(tried_models(name))


def normalize_model(model: str) -> str:
    match = MODEL_SUFFIX.fullmatch(model)
    return match.group(1) if match else model


def spawn_slot_suffix(slot: str, role: str) -> str:
    if not slot or slot == role:
        return ""
    return f" slot={slot}"


def project_context_files(directory: str | Path) -> list[Path]:
    found: list[Path] = []
    current = Path(directory)
    while True:
        for candidate in CONTEXT_FILES:
            file = current / candidate
            if file.is_file():
                found.insert(0, file)
                break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return found


def _json_lines(target: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return records
    for line in text.split("\n"):
        if not line.strip():
            continue
        try:
            value: Any = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append({str(key): item for key, item in value.items()})
    return records


def _usage_digits(usage: Any, keys: Sequence[str]) -> int:
    if not isinstance(usage, dict):
        return 0
    total = 0
    for key in keys:
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            total += value
    return total


def agent_session(name: str, transport: WorkerTransport) -> str:
    try:
        status = transport.status(environment.run_dir(), name)
    except Exception:
        return read_session(name)
    if status.session_file:
        return status.session_file
    return read_session(name)


def _ctx_from_session(session: str) -> str:
    records = _json_lines(Path(session))
    for record in reversed(records):
        message = record.get("message")
        if record.get("type") != "message" or not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        usage = message.get("usage")
        if usage is None:
            continue
        return f"{_usage_digits(usage, CONTEXT_USAGE_KEYS) // 1000}k"
    return ""


def agent_ctx(name: str, transport: WorkerTransport) -> str:
    session = agent_session(name, transport)
    if session and Path(session).is_file():
        return _ctx_from_session(session)
    try:
        return transport.status(environment.run_dir(), name).ctx or ""
    except Exception:
        return _ctx_from_session(session) if session else ""


def _usage_int(usage: dict[str, Any], key: str) -> int:
    value = usage.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _usage_cost(usage: dict[str, Any]) -> float | None:
    cost = usage.get("cost")
    if not isinstance(cost, dict):
        return None
    total = cost.get("total")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        return None
    return float(total)


def _session_lines(session: str) -> list[str]:
    try:
        with Path(session).open(encoding="utf-8", errors="replace", newline="\n") as handle:
            return [line.removesuffix("\n") for line in handle]
    except OSError:
        return []


def _parse_line(line: str) -> dict[str, Any]:
    try:
        value: Any = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return {}
    if isinstance(value, dict):
        return {str(key): item for key, item in value.items()}
    return {}


def ask_session_usage(
    name: str,
    transport: WorkerTransport | int | tuple[str, int] | None = None,
    *,
    session_file: str | None = None,
    offset: int | None = None,
    mark: tuple[str, int] | None = None,
    model: str = "",
) -> dict[str, Any]:
    session = session_file or ""
    mark_offset = offset
    if isinstance(transport, int):
        session = session or name
        if mark_offset is None:
            mark_offset = transport
    elif isinstance(transport, tuple):
        session = session or name
        if mark_offset is None:
            mark_offset = transport[1]
    elif session_file is None:
        session = agent_session(name, transport) if transport is not None else read_session(name)
    if mark_offset is None and mark is not None:
        mark_offset = mark[1] if mark[0] == session else 0
    if mark_offset is None:
        mark = read_mark(name)
        mark_offset = mark[1] if mark is not None and mark[0] == session else 0
    lines = _session_lines(session)
    session_id = Path(session).stem if session else ""
    for line in lines:
        record = _parse_line(line)
        if record.get("type") == "session":
            header_id = record.get("id")
            if isinstance(header_id, str) and header_id:
                session_id = header_id
            break
    slice_lines = lines[mark_offset:] if mark_offset > 0 else lines
    usage_entries: list[dict[str, Any]] = []
    tokens = 0
    cost_total: float | None = None
    tool_calls = 0
    session_compactions = 0
    first_model = ""
    for index, line in enumerate(slice_lines):
        record = _parse_line(line)
        if record.get("type") == "compaction":
            session_compactions += 1
            continue
        if record.get("type") != "message":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        if message.get("role") != "assistant":
            continue
        usage = message.get("usage")
        content = message.get("content")
        calls = 0
        if isinstance(content, list):
            calls = sum(
                1 for item in content if isinstance(item, dict) and item.get("type") == "toolCall"
            )
        tool_calls += calls
        usage_dict = usage if isinstance(usage, dict) else {}
        entry_model = message.get("model") or message.get("modelId") or model or ""
        if not first_model and entry_model:
            first_model = str(entry_model)
        entry_input = _usage_int(usage_dict, "input")
        entry_output = _usage_int(usage_dict, "output")
        entry_cache_read = _usage_int(usage_dict, "cacheRead")
        entry_cache_write = _usage_int(usage_dict, "cacheWrite")
        tokens += entry_input + entry_output + entry_cache_read + entry_cache_write
        entry_cost = _usage_cost(usage_dict)
        if entry_cost is not None:
            cost_total = entry_cost if cost_total is None else cost_total + entry_cost
        entry_id = record.get("id") or message.get("id") or f"line-{mark_offset + index}"
        ts_value = record.get("timestamp")
        if ts_value is None:
            ts_value = message.get("timestamp")
        usage_entries.append(
            {
                "entry_id": str(entry_id),
                "ts": "" if ts_value is None else str(ts_value),
                "model": str(entry_model),
                "input": entry_input,
                "output": entry_output,
                "cache_read": entry_cache_read,
                "cache_write": entry_cache_write,
                "cost_usd": entry_cost,
            }
        )
    return {
        "model": model or first_model,
        "session_file": session,
        "session_id": session_id,
        "tokens": tokens,
        "cost_usd": cost_total,
        "turns": len(usage_entries),
        "tool_calls": tool_calls,
        "session_compactions": session_compactions,
        "usage_entries": usage_entries,
    }


def archive_ask_attempt(
    name: str, transport: WorkerTransport | None = None
) -> dict[str, Any] | None:
    session = agent_session(name, transport) if transport is not None else read_session(name)
    if not session or not Path(session).is_file():
        return None
    mark = read_mark(name)
    offset = mark[1] if mark is not None and mark[0] == session else 0
    model = read_model(name)
    attempt = ask_session_usage(name, transport, session_file=session, offset=offset, model=model)
    key = f"{session}@{offset}@{model}"
    attempts = read_attempts(name)
    keys = read_lines(name, "attempt-keys")
    if key in keys:
        for existing in attempts:
            if (
                str(existing.get("session_file", "")) == session
                and str(existing.get("model", "")) == model
            ):
                return existing
        return attempt
    attempts.append(attempt)
    write_raw(name, "attempts", json.dumps(attempts, separators=(",", ":")) + "\n")
    write_lines(name, "attempt-keys", [*keys, key])
    return attempt
