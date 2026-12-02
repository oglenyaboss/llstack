from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

INVALID = "zcode-hook: invalid hook input\n"
REPORT_TIMEOUT_S = 2.0
REPORT_SOURCE = "llstack:zcode"
REPORT_AGENT = "zcode"
EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
)
RECORDED = ("SessionStart", "UserPromptSubmit", "Stop")
STATES = {
    "SessionStart": "idle",
    "UserPromptSubmit": "working",
    "PreToolUse": "working",
    "PermissionRequest": "blocked",
    "PostToolUse": "working",
    "PostToolUseFailure": "working",
    "Stop": "idle",
}
ALIASES = (
    ("hook_event_name", "hookEventName"),
    ("session_id", "sessionId"),
    ("turn_id", "turnId"),
    ("trace_id", "traceId"),
)


def canonicalize(value: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(value)
    for snake, camel in ALIASES:
        if camel in normalized:
            normalized.pop(snake, None)
        elif snake in normalized:
            normalized[camel] = normalized.pop(snake)
    return normalized


def _report(session: str, pane_state: str, events: Path) -> None:
    if os.environ.get("HERDR_ENV") != "1":
        return
    pane = os.environ.get("HERDR_PANE_ID", "")
    if not pane:
        return
    binary = os.environ.get("HERDR_BIN_PATH") or "herdr"
    try:
        subprocess.run(
            [
                binary,
                "pane",
                "report-agent",
                "--source",
                REPORT_SOURCE,
                "--agent",
                REPORT_AGENT,
                "--state",
                pane_state,
                pane,
                "--agent-session-id",
                session,
                "--agent-session-path",
                str(events),
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=REPORT_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def _invalid() -> int:
    sys.stderr.write(INVALID)
    return 1


def _append_event(events: Path, record: dict[str, Any]) -> None:
    descriptor = os.open(events, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":"), ensure_ascii=False) + "\n")
        handle.flush()
    os.chmod(events, 0o600)


def _context_json(context: Path) -> str | None:
    try:
        text = context.read_bytes().decode("utf-8", "replace")
    except OSError:
        return None
    payload = {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": text,
        }
    }
    return json.dumps(payload, ensure_ascii=False)


def main(argv: Sequence[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else list(argv)
    if len(arguments) != 1 or not arguments[0]:
        return _invalid()
    try:
        state = Path(arguments[0])
        state.mkdir(parents=True, exist_ok=True)
        state = state.resolve()
    except OSError:
        return _invalid()
    try:
        raw = sys.stdin.buffer.read().decode("utf-8")
        value: Any = json.loads(raw)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return _invalid()
    if not isinstance(value, dict):
        return _invalid()
    event = canonicalize({str(key): item for key, item in value.items()})
    name = event.get("hookEventName")
    if not isinstance(name, str) or name not in EVENTS:
        return _invalid()
    session = event.get("sessionId")
    if not isinstance(session, str) or not session:
        return _invalid()
    events = state / "events.jsonl"
    if name in RECORDED:
        try:
            _append_event(events, event)
        except OSError:
            return 1
    if name == "SessionStart":
        output = _context_json(state / "context.md")
        if output is not None:
            sys.stdout.write(output + "\n")
            sys.stdout.flush()
    _report(session, STATES[name], events)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
