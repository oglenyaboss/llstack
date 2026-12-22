from __future__ import annotations

import re
import subprocess
from pathlib import Path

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
