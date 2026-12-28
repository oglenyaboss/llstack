from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import cast

from . import env as environment
from . import gitops, journal, reply, state
from .errors import HdError
from .transport import WorkerTransport


def screen_tail(name: str, *, transport: WorkerTransport) -> str:
    try:
        return transport.peek(environment.run_dir(), name, 40)
    except HdError:
        return ""


_STATUS_LINE = re.compile(r"^\s*(?:status|статус)\s*:", re.IGNORECASE)


def rewrite_status_failed(text: str, status: str = "failed") -> str:
    rewritten: list[str] = []
    replaced = False
    replacement = f"STATUS: {status}"
    for line in text.splitlines():
        if _STATUS_LINE.match(line):
            if not replaced:
                rewritten.append(replacement)
                replaced = True
        else:
            rewritten.append(line)
    if not replaced:
        rewritten.insert(0, replacement)
    return "\n".join(rewritten)


def apply_critic_disposition(name: str, text: str) -> str:
    disposition = state.read_critic_disposition(name)
    if disposition is None:
        return text
    kind, reason = disposition
    status = "provider_error" if kind == "provider_error" else "failed"
    return f"{rewrite_status_failed(text, status)}\n--- critic: {kind} ({reason})"


_ASK_ID = re.compile(r"[0-9A-Za-z_-]+")
_RESULT_STRING_FIELDS = (
    "ask_id",
    "name",
    "role",
    "model",
    "status",
    "final_outcome",
    "head",
    "base_tree",
    "tree_snapshot",
    "brief_path",
    "payload_path",
)
_GATE_NAMES = ("check", "red", "scope", "claims")
_GATE_BOOL_FIELDS = ("ran", "ok", "skipped")


def _corrupt_result(name: str, target_id: str, detail: str = "") -> HdError:
    suffix = f": {detail}" if detail else ""
    return HdError(f"corrupt result for {name} ({target_id}){suffix}")


def _is_bool(value: object) -> bool:
    return isinstance(value, bool)


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_optional_int(value: object) -> bool:
    return value is None or _is_int(value)


def _is_string_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _require_gate_field(
    name: str,
    target_id: str,
    gate_name: str,
    gate: dict[str, object],
    field: str,
    valid: Callable[[object], bool],
) -> None:
    if field not in gate or not valid(gate[field]):
        raise _corrupt_result(name, target_id, f"missing or invalid gates.{gate_name}.{field}")


def _validate_result(parsed: object, *, name: str, target_id: str) -> None:
    if not isinstance(parsed, dict):
        raise _corrupt_result(name, target_id)
    data = {str(key): value for key, value in parsed.items()}
    schema = data.get("schema_version")
    if isinstance(schema, bool) or not isinstance(schema, int) or schema != 1:
        raise _corrupt_result(name, target_id, "unsupported schema_version")
    if data.get("ask_id") != target_id:
        raise _corrupt_result(name, target_id, "ask_id mismatch")
    if data.get("name") != name:
        raise HdError(f"no result for {name} (ask_id {target_id} belongs to {data.get('name')})")
    for field in _RESULT_STRING_FIELDS:
        value = data.get(field)
        if field not in data or not isinstance(value, str):
            raise _corrupt_result(name, target_id, f"missing or invalid {field}")
    gates = data.get("gates")
    if not isinstance(gates, dict):
        raise _corrupt_result(name, target_id, "missing or invalid gates")
    gate_map = {str(key): value for key, value in gates.items()}
    for gate_name in _GATE_NAMES:
        gate = gate_map.get(gate_name)
        if not isinstance(gate, dict):
            raise _corrupt_result(name, target_id, f"missing or invalid gates.{gate_name}")
        gate_data = {str(key): value for key, value in gate.items()}
        for flag in _GATE_BOOL_FIELDS:
            _require_gate_field(name, target_id, gate_name, gate_data, flag, _is_bool)
        if gate_name == "check":
            _require_gate_field(
                name, target_id, gate_name, gate_data, "exit_code", _is_optional_int
            )
            _require_gate_field(name, target_id, gate_name, gate_data, "timed_out", _is_bool)
            if gate_data["ok"] is True and gate_data["exit_code"] not in (0, None):
                raise _corrupt_result(name, target_id, "gates.check.ok contradicts exit_code")
        elif gate_name == "red":
            _require_gate_field(
                name, target_id, gate_name, gate_data, "exit_code", _is_optional_int
            )
            if gate_data["ran"] is True and gate_data["ok"] is True and gate_data["exit_code"] == 0:
                raise _corrupt_result(name, target_id, "gates.red.ok contradicts exit_code 0")
        elif gate_name == "scope":
            _require_gate_field(name, target_id, gate_name, gate_data, "changed", _is_string_list)
            _require_gate_field(name, target_id, gate_name, gate_data, "outside", _is_string_list)
            _require_gate_field(name, target_id, gate_name, gate_data, "base_diverged", _is_bool)
        elif gate_name == "claims":
            for field in ("cited", "bad", "absent", "found"):
                _require_gate_field(name, target_id, gate_name, gate_data, field, _is_int)
                if cast(int, gate_data[field]) < 0:
                    raise _corrupt_result(name, target_id, f"gates.claims.{field} is negative")
            _require_gate_field(name, target_id, gate_name, gate_data, "autofix_skipped", _is_bool)
            if gate_data["ok"] is True and (
                cast(int, gate_data["bad"]) > 0 or cast(int, gate_data["found"]) > 0
            ):
                raise _corrupt_result(name, target_id, "gates.claims.ok contradicts bad/found")


def cmd_result_json(name: str, *, ask_id: str | None = None) -> str:
    target_id = ask_id if ask_id is not None else state.read_last_result(name)
    if not target_id:
        raise HdError(f"no result for {name}")
    if not _ASK_ID.fullmatch(target_id):
        raise HdError(f"invalid ask_id {target_id}")
    if (
        target_id == state.read_ask_id(name)
        and state.exists(name, "ask-start")
        and not state.exists(name, "ask-end")
    ):
        if ask_id is not None:
            raise HdError(f"no result for ask_id {target_id}")
        raise HdError(f"no result for {name} (ask_id {target_id})")
    target = state.result_path(target_id)
    try:
        raw = target.read_text(encoding="utf-8")
    except FileNotFoundError:
        if ask_id is not None:
            raise HdError(f"no result for ask_id {ask_id}") from None
        raise HdError(f"no result for {name} (ask_id {target_id})") from None
    except (OSError, UnicodeDecodeError) as error:
        raise _corrupt_result(name, target_id, str(error)) from None
    try:
        parsed: object = json.loads(raw)
    except json.JSONDecodeError as error:
        raise _corrupt_result(name, target_id, error.msg) from None
    _validate_result(parsed, name=name, target_id=target_id)
    return raw.rstrip("\n")


def print_result(name: str, *, transport: WorkerTransport, show_unsettled: bool = True) -> str:
    session = state.agent_session(name, transport)
    text = ""
    session_text = ""
    if session and Path(session).is_file():
        mark = reply.read_mark_file(state.path(name, "mark"))
        session_text = reply.reply_text(reply.new_entries(session, mark))
    if state.exists(name, "ask-end"):
        text = state.read_reply_text(name) or session_text
    else:
        text = session_text
    if not text:
        text = state.read_reply_text(name)
    unsettled = (
        show_unsettled and state.exists(name, "ask-start") and not state.exists(name, "ask-end")
    )
    if not text:
        tail = screen_tail(name, transport=transport)
        result = f"STATUS: no_reply\n--- screen tail:\n{tail}"
        if unsettled:
            result += f"\n[unsettled — run hd wait {name}]"
        return apply_critic_disposition(name, result)
    ctx = state.agent_ctx(name, transport)
    result = f"{text}\nctx={ctx}"
    if unsettled:
        result += f"\n[unsettled — run hd wait {name}]"
    return apply_critic_disposition(name, result)


def cmd_diff(name: str, *arguments: str) -> subprocess.CompletedProcess[bytes]:
    base = state.read_base(name)
    if not base:
        raise HdError(f"no snapshot for {name} (cwd is not a git tree)")
    cwd = state.read_cwd(name)
    return subprocess.run(
        ["git", "-C", cwd, "diff", *arguments, base, gitops.snapshot_tree(cwd)],
        capture_output=True,
    )


def cmd_peek(name: str, lines: int, *, transport: WorkerTransport) -> str:
    run_dir = environment.run_dir()
    try:
        text = transport.peek(run_dir, name, lines)
    except HdError as error:
        raise HdError(str(error)) from None
    if not text and transport.probe(run_dir, name) == "dead" and not state.exists(name, "role"):
        raise HdError(f"no agent {name}")
    return text


def cmd_ls(*, transport: WorkerTransport) -> str:
    run_dir = environment.run_dir()
    lines: list[str] = []
    for file in sorted(run_dir.glob("*.role")):
        name = file.name[: -len(".role")]
        status = transport.status(run_dir, name)
        if status.liveness == "dead":
            continue
        role = state.read_role(name)
        suffix = state.spawn_slot_suffix(state.read(name, "slot"), role)
        ctx = state.agent_ctx(name, transport)
        lines.append(
            f"{name} {role}{suffix} {status.state} ctx={ctx} model={state.read_model(name)}"
        )
    return "\n".join(lines)


def cmd_note(name: str, text: str) -> str:
    try:
        journal.journal_note(
            name, text, run_dir=environment.run_dir(), run_root=environment.run_root()
        )
    except OSError as error:
        raise HdError(f"failed to append note to journal: {error}") from None
    return f"noted in {environment.run_root() / 'journal.jsonl'}"


def cmd_friction(text: str, agent: str | None = None, kind: str | None = None) -> str:
    run_root = environment.run_root()
    try:
        journal.journal_friction(text, run_root=run_root, agent=agent, kind=kind)
    except OSError as error:
        raise HdError(f"failed to append friction to journal: {error}") from None
    return f"recorded friction in {run_root / 'journal.jsonl'}"
