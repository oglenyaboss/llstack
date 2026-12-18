from __future__ import annotations

import json
import os
import re
import socket
import sys
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, gitops, locks, verify
from . import env as hd_env
from .errors import HdError
from .verify import Claims

JOURNAL_TIMEOUT_S = locks.JOURNAL_TIMEOUT_S
journal_lock = locks.journal_lock

INTEGER = re.compile(r"-?[0-9]+")


def _read(run_dir: Path, name: str, suffix: str, default: str = "") -> str:
    try:
        return (run_dir / f"{name}.{suffix}").read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return default


def _decode_line_list(data: bytes) -> list[str]:
    if data.startswith(b"\x00"):
        body = data[1:]
        if not body:
            return []
        parts = body.split(b"\x00")
        if parts and parts[-1] == b"":
            parts.pop()
        return [part.decode("utf-8", "replace") for part in parts]
    text = data.decode("utf-8", "replace")
    if not text:
        return []
    core = text[:-1] if text.endswith("\n") else text
    if not core:
        return []
    return core.split("\n")


def _lines(run_dir: Path, name: str, suffix: str) -> list[str]:
    try:
        target = run_dir / f"{name}.{suffix}"
        if suffix in ("scope", "changed", "outside"):
            return _decode_line_list(target.read_bytes())
        return target.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []


def _timestamp(now: datetime | None) -> str:
    moment = datetime.now().astimezone() if now is None else now
    return moment.strftime("%Y-%m-%dT%H:%M:%S%z")


def _project(cwd: str) -> str:
    return str(gitops.git_toplevel(cwd) or cwd)


def _brief(out: str) -> str:
    if not out:
        return ""
    if out.endswith(".md"):
        return f"{out[:-3]}.brief"
    return f"{out}.brief"


def _red_exit(run_dir: Path, name: str) -> int | None:
    value = _read(run_dir, name, "red-exit").strip()
    return int(value) if INTEGER.fullmatch(value) else None


def _int_field(run_dir: Path, name: str, suffix: str) -> int | None:
    value = _read(run_dir, name, suffix)
    return int(value) if value.strip().isdigit() else None


def _error_lines(run_dir: Path, name: str, suffix: str) -> list[str]:
    value = _read(run_dir, name, suffix)
    if not value:
        return []
    try:
        parsed: Any = json.loads(value)
    except json.JSONDecodeError:
        return value.splitlines()
    if isinstance(parsed, list) and all(isinstance(item, str) for item in parsed):
        return list(parsed)
    return value.splitlines()


def _claims(claims: Claims | Mapping[str, int] | None) -> dict[str, int] | None:
    if claims is None:
        return None
    if isinstance(claims, Claims):
        return claims.as_dict()
    return {str(key): int(value) for key, value in claims.items()}


def _status(reply: str) -> str:
    for line in reply.splitlines():
        if "STATUS" in line:
            return line.strip()
    return ""


def _append(path: Path, event: Mapping[str, Any], *, timeout_s: float | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    effective_timeout = locks.JOURNAL_TIMEOUT_S if timeout_s is None else timeout_s
    context = locks.journal_lock(path.parent, timeout_s=effective_timeout)
    with context:
        verify.raise_if_cancelled()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(dict(event), separators=(",", ":"), ensure_ascii=False) + "\n")


def _host() -> str:
    return os.environ.get("HD_HOST") or socket.gethostname()


def _lead_session(explicit: str | None, directory: Path) -> str:
    if explicit is not None:
        return explicit
    if directory.parent.name == "sessions" and directory.name:
        return directory.name
    try:
        return hd_env.session_dir_name()
    except HdError:
        return ""


def _v2_fields(
    cwd: str,
    *,
    lead_session: str | None,
    directory: Path,
) -> dict[str, Any]:
    return {
        "v": 2,
        "event_id": uuid.uuid4().hex,
        "host": _host(),
        "lead_session": _lead_session(lead_session, directory),
        "repo_root": str(gitops.git_common_root(cwd) or _project(cwd)),
        "branch": gitops.git_branch(cwd),
    }


def _harness(agent: str) -> str:
    return "pi_rpc" if agent == "pi" else agent


def _agent_fields(
    directory: Path, name: str, agent: str, role: str, *, include_review_id: bool = True
) -> dict[str, Any]:
    return {
        "harness": _harness(agent),
        "slot": _read(directory, name, "slot") or role,
        "thinking": _read(directory, name, "thinking"),
        "review_id": _read(directory, name, "review-id").strip() if include_review_id else "",
    }


def journal_ask(
    name: str,
    claims: Claims | Mapping[str, int] | None,
    *,
    run_dir: str | Path,
    run_root: str | Path | None = None,
    reply: str = "",
    ctx: str = "",
    now: datetime | None = None,
    status_override: str | None = None,
    lead_session: str | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    directory = Path(run_dir)
    root = Path(run_root) if run_root is not None else directory.parent
    out = _read(directory, name, "out")
    cwd = _read(directory, name, "cwd") or str(Path.cwd())
    role = _read(directory, name, "role", "unknown") or "unknown"
    agent = _read(directory, name, "agent", "pi") or "pi"
    model = _read(directory, name, "model", f"{agent} default") or f"{agent} default"
    autofix = _read(directory, name, "autofix")
    moment = datetime.now().astimezone() if now is None else now
    event: dict[str, Any] = {
        "event": "ask",
        "ts": _timestamp(moment),
        "project": _project(cwd),
        "name": name,
        "role": role,
        "agent": agent,
        "model": model,
        "models": [*_lines(directory, name, "tried"), model],
        "fallback_errors": _lines(directory, name, "tried-errors"),
        "status": status_override if status_override is not None else _status(reply),
        "autofix": int(autofix) if autofix.isdigit() else 0,
        "autofix_reasons": _lines(directory, name, "autofix-reasons"),
        "head": _read(directory, name, "head"),
        "base": _read(directory, name, "base"),
        "check": _read(directory, name, "check"),
        "check_exit": _read(directory, name, "check-exit"),
        "scope": _lines(directory, name, "scope"),
        "changed": _lines(directory, name, "changed"),
        "outside_scope": _lines(directory, name, "outside"),
        "concurrent": _lines(directory, name, "concurrent"),
        "ctx": ctx,
        "brief": _brief(out),
        "payload": out,
        "claims": _claims(claims),
        "red_exit": _red_exit(directory, name),
        "submit_ts": _int_field(directory, name, "submit-ts"),
        "reply_ts": _int_field(directory, name, "reply-ts"),
        "model_s": _int_field(directory, name, "model-s"),
        "gates_s": _int_field(directory, name, "gates-s"),
        "gate_end_ts": int(moment.timestamp()),
        "provider_errors": _error_lines(directory, name, "provider-errors"),
    }
    if "HD_CONFIG" in os.environ:
        event["config"] = os.fsencode(config.config_path()).decode("utf-8", "backslashreplace")
    event.update(_v2_fields(cwd, lead_session=lead_session, directory=directory))
    event.update(_agent_fields(directory, name, agent, role))
    try:
        _append(root / "journal.jsonl", event, timeout_s=timeout_s)
    except OSError as error:
        print(f"hd: warning: failed to append ask to journal: {error}", file=sys.stderr)
    return event


def journal_friction(
    text: str,
    *,
    run_root: str | Path,
    cwd: str | Path | None = None,
    now: datetime | None = None,
    agent: str | None = None,
    kind: str | None = None,
    lead_session: str | None = None,
    run_dir: str | Path | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    root = Path(run_root)
    resolved_cwd = str(Path.cwd()) if cwd is None else str(cwd)
    event: dict[str, Any] = {
        "event": "friction",
        "ts": _timestamp(now),
        "project": _project(resolved_cwd),
        "text": text,
    }
    if agent:
        event["name"] = agent
    if kind:
        event["kind"] = kind
    directory = Path(run_dir) if run_dir is not None else root
    event.update(_v2_fields(resolved_cwd, lead_session=lead_session, directory=directory))
    _append(root / "journal.jsonl", event, timeout_s=timeout_s)
    return event


def journal_note(
    name: str,
    text: str,
    *,
    run_dir: str | Path,
    run_root: str | Path | None = None,
    now: datetime | None = None,
    lead_session: str | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    directory = Path(run_dir)
    root = Path(run_root) if run_root is not None else directory.parent
    out = _read(directory, name, "out")
    cwd = _read(directory, name, "cwd") or str(Path.cwd())
    role = _read(directory, name, "role", "unknown") or "unknown"
    agent = _read(directory, name, "agent", "pi") or "pi"
    model = _read(directory, name, "model", f"{agent} default") or f"{agent} default"
    event: dict[str, Any] = {
        "event": "note",
        "ts": _timestamp(now),
        "project": _project(cwd),
        "name": name,
        "role": role,
        "agent": agent,
        "model": model,
        "brief": _brief(out),
        "text": text,
    }
    event.update(_v2_fields(cwd, lead_session=lead_session, directory=directory))
    event.update(_agent_fields(directory, name, agent, role))
    _append(root / "journal.jsonl", event, timeout_s=timeout_s)
    return event


def journal_rejected(
    name: str,
    kind: str,
    reasons: Sequence[str],
    *,
    run_dir: str | Path,
    run_root: str | Path | None = None,
    role: str | None = None,
    cwd: str | None = None,
    now: datetime | None = None,
    lead_session: str | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    directory = Path(run_dir)
    root = Path(run_root) if run_root is not None else directory.parent
    resolved_cwd = cwd or _read(directory, name, "cwd") or str(Path.cwd())
    resolved_role = role or _read(directory, name, "role", "unknown") or "unknown"
    agent = _read(directory, name, "agent", "pi") or "pi"
    model = _read(directory, name, "model", f"{agent} default") or f"{agent} default"
    event: dict[str, Any] = {
        "event": "rejected",
        "ts": _timestamp(now),
        "project": _project(resolved_cwd),
        "name": name,
        "role": resolved_role,
        "agent": agent,
        "model": model,
        "kind": kind,
        "reasons": [line.strip() for line in reasons if line.strip()],
    }
    event.update(_v2_fields(resolved_cwd, lead_session=lead_session, directory=directory))
    event.update(_agent_fields(directory, name, agent, resolved_role, include_review_id=False))
    _append(root / "journal.jsonl", event, timeout_s=timeout_s)
    return event
