from __future__ import annotations

import re
import subprocess
from pathlib import Path

from . import env as environment
from . import herdr, journal, reply, state
from .errors import HdError
from .herdr import HerdrClient, json_field
from .zcode_iface import ZCodeAdapter


def _text(value: object) -> str:
    return "null" if value is None else str(value)


def _agent_read(name: str, lines: int, *, client: HerdrClient) -> subprocess.CompletedProcess[str]:
    primary = client.agent_read(state.agent_target(name), source="recent-unwrapped", lines=lines)
    if primary.returncode == 0:
        return primary
    visible = client.agent_read(state.agent_target(name), source="visible", lines=lines)
    return visible if visible.returncode == 0 else primary


def screen_tail(name: str, *, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if state.read_kind(name) == "zcode":
        pane = zcode.pane(name)
        if pane and client.pane_get(pane).returncode == 0:
            return client.pane_read(pane, source="visible").stdout
        return "SCREEN TAIL"
    return _agent_read(name, 40, client=client).stdout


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


def print_result(
    name: str, *, client: HerdrClient, zcode: ZCodeAdapter, show_unsettled: bool = True
) -> str:
    kind = state.read_kind(name)
    if kind == "zcode":
        text = zcode.reply_text(name)
    else:
        session = state.agent_session(name, client)
        if not session or not Path(session).is_file():
            raise HdError(f"no session file for {name}")
        mark = reply.read_mark_file(state.path(name, "mark"))
        text = reply.reply_text(reply.new_entries(session, mark), kind)
    unsettled = (
        show_unsettled and state.exists(name, "ask-start") and not state.exists(name, "ask-end")
    )
    if not text:
        tail = screen_tail(name, client=client, zcode=zcode)
        result = f"STATUS: no_reply\n--- screen tail:\n{tail}"
        if unsettled:
            result += f"\n[unsettled — run hd wait {name}]"
        return apply_critic_disposition(name, result)
    ctx = zcode.ctx(name) if kind == "zcode" else state.agent_ctx(name, client)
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
        ["git", "-C", cwd, "diff", *arguments, base, herdr.snapshot_tree(cwd)],
        capture_output=True,
    )


def cmd_peek(name: str, lines: int, *, client: HerdrClient) -> str:
    completed = _agent_read(name, lines, client=client)
    if completed.returncode != 0:
        raise HdError(completed.stderr.strip() or f"no agent {name}")
    return completed.stdout


def cmd_ls(*, client: HerdrClient) -> str:
    lines: list[str] = []
    for file in sorted(environment.run_dir().glob("*.role")):
        name = file.name[: -len(".role")]
        response = client.agent_get(state.agent_target(name))
        if response.returncode != 0:
            continue
        role = state.read_role(name)
        suffix = state.spawn_slot_suffix(state.read(name, "slot"), role)
        status = _text(json_field(response, "result", "agent", "agent_status"))
        pane = _text(json_field(response, "result", "agent", "pane_id"))
        ctx = state.agent_ctx(name, client)
        lines.append(
            f"{name} {role}{suffix} {status} {pane} ctx={ctx} model={state.read_model(name)}"
        )
    return "\n".join(lines)


def cmd_note(name: str, text: str) -> str:
    journal.journal_note(name, text, run_dir=environment.run_dir())
    return f"noted in {environment.run_root() / 'journal.jsonl'}"


def cmd_friction(text: str) -> str:
    run_root = environment.run_root()
    journal.journal_friction(text, run_root=run_root)
    return f"recorded friction in {run_root / 'journal.jsonl'}"
