from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import env as environment
from . import reply
from .config import FallbackEntry
from .herdr import HerdrClient, git_toplevel, json_field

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


def read_rollout(name: str) -> str:
    return read(name, "rollout")


def read_concurrent(name: str) -> list[str]:
    return read_lines(name, "concurrent")


def read_claims(name: str) -> str:
    return read(name, "claims")


def read_mark(name: str) -> tuple[str, int] | None:
    lines = read_lines(name, "mark")
    if len(lines) != 2:
        return None
    offset = _int(lines[1])
    return (lines[0], offset) if offset is not None else None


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


def preserve_pane(name: str, pane: str) -> None:
    previous = read(name, "pane")
    if not previous or previous == pane or not exists(name, "role"):
        return
    guard = f"{name}-pane-{uuid.uuid4().hex}"
    for suffix in ("cwd", "pane", "herdr-endpoint"):
        write(guard, suffix, read(name, suffix))
    write(guard, "ask-start", "0")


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


def write_rollout(name: str, rollout: str) -> None:
    write(name, "rollout", rollout)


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


def agent_target(name: str) -> str:
    if read_kind(name) == "zcode":
        return read(name, "zcode/pane")
    return environment.target(name)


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
    for line in text.splitlines():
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


def codex_session(name: str) -> str:
    rollout = read_rollout(name)
    if rollout and Path(rollout).is_file():
        return rollout
    out_file = path(name, "out")
    agent_file = path(name, "agent")
    if not out_file.is_file() or not agent_file.is_file():
        return rollout
    sessions = environment.home() / ".codex" / "sessions"
    if not sessions.is_dir():
        return rollout
    threshold = agent_file.stat().st_mtime
    needle = read_out(name)
    for candidate in sorted(sessions.rglob("rollout-*.jsonl")):
        try:
            if candidate.stat().st_mtime <= threshold:
                continue
            content = candidate.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not needle or needle in content:
            write_rollout(name, str(candidate))
            return str(candidate)
    return rollout


def agent_session(name: str, client: HerdrClient) -> str:
    kind = read_kind(name)
    if kind == "codex":
        return codex_session(name)
    if kind == "zcode":
        return str(path(name, "zcode/events.jsonl"))
    value = json_field(
        client.agent_get(agent_target(name)), "result", "agent", "agent_session", "value"
    )
    return value if isinstance(value, str) else ""


def _zcode_ctx(name: str) -> str:
    database = path(name, "zcode/db/db.sqlite")
    if not database.is_file():
        return ""
    try:
        connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
    except (OSError, sqlite3.Error):
        return ""
    try:
        row = connection.execute(
            "SELECT input_tokens / 1000 FROM model_usage"
            " WHERE input_tokens > 0 ORDER BY started_at DESC, rowid DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        connection.close()
    if row is None or not isinstance(row[0], int):
        return ""
    return f"{row[0]}k"


def agent_ctx(name: str, client: HerdrClient) -> str:
    kind = read_kind(name)
    if kind == "zcode":
        return _zcode_ctx(name)
    session = agent_session(name, client)
    if not session:
        return ""
    records = _json_lines(Path(session))
    for record in reversed(records):
        if kind == "codex":
            payload = record.get("payload")
            if record.get("type") != "event_msg" or not isinstance(payload, dict):
                continue
            if payload.get("type") != "token_count":
                continue
            info = payload.get("info")
            usage = info.get("last_token_usage") if isinstance(info, dict) else None
            if usage is None:
                continue
            return f"{_usage_digits(usage, ('input_tokens',)) // 1000}k"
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


def agent_workspace(
    cwd: str | Path, client: HerdrClient, env: Mapping[str, str] | None = None
) -> str:
    source = environment.environment(env)
    lead = source.get("HERDR_WORKSPACE_ID")
    if not lead:
        pane = json_field(
            client.pane_get(environment.pane_id(source)),
            "result",
            "pane",
            "workspace_id",
        )
        lead = pane if isinstance(pane, str) else ""
    top = git_toplevel(cwd)
    matches: list[str] = []
    if top is not None:
        workspaces = json_field(client.workspace_list(), "result", "workspaces")
        if isinstance(workspaces, list):
            for entry in workspaces:
                if not isinstance(entry, dict):
                    continue
                worktree = entry.get("worktree")
                checkout = worktree.get("checkout_path") if isinstance(worktree, dict) else None
                identifier = entry.get("workspace_id")
                if (
                    isinstance(checkout, str)
                    and os.path.realpath(checkout) == os.path.realpath(top)
                    and isinstance(identifier, str)
                ):
                    matches.append(identifier)
    if lead in matches:
        return str(lead)
    return matches[0] if matches else str(lead or "")
