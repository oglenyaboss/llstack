from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, Union

from .errors import HdError

Entry = Union[str, Mapping[str, Any]]
ZcodeReply = Callable[[Sequence[Entry]], str]
ZcodeError = Callable[[Sequence[Entry]], str]

STATUS_LINE = re.compile(r"^\s*(STATUS|СТАТУС)\s*:")
STATUS_ANY = re.compile(r"STATUS|СТАТУС")
LEGACY_MARK = re.compile(r"(.*)\s([0-9]+)")
DIGITS = re.compile(r"[0-9]+")
CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)\b(authorization|proxy-authorization|x-api-key|api[-_]?key|access[-_]?token|"
    r"refresh[-_]?token|id[-_]?token|client[-_]?secret|secret|password|token)\b"
    "[\"']?(\\s*[:=]\\s*)(?!\\[REDACTED\\])(?:\"[^\"]*\"|'[^']*'|[^\\s,;}\\]\n]+)"
)
AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]+")
API_TOKEN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|"
    r"AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})\b"
)
URL_CREDENTIALS = re.compile(r"://(?!\[REDACTED\]@)[^/\s@]+@")


def session_mark_read(mark_file: str | Path) -> tuple[str, int]:
    first = ""
    second = ""
    try:
        with Path(mark_file).open(encoding="utf-8", errors="replace") as handle:
            first = handle.readline().rstrip("\n")
            second = handle.readline().rstrip("\n")
    except OSError:
        pass
    if DIGITS.fullmatch(second):
        return first, int(second)
    match = LEGACY_MARK.fullmatch(first)
    if match:
        return match.group(1), int(match.group(2))
    return first, 0


def read_mark_file(mark_file: str | Path) -> tuple[str, int] | None:
    if not Path(mark_file).is_file():
        return None
    return session_mark_read(mark_file)


def new_entries(session: str | Path, mark: tuple[str, int] | None) -> list[str]:
    target = Path(session)
    if not target.is_file():
        raise HdError(f"no session file for {session}")
    with target.open(encoding="utf-8", errors="replace", newline="\n") as handle:
        lines = [line.removesuffix("\n") for line in handle]
    offset = 0
    if mark is not None and mark[0] == str(session):
        offset = mark[1]
    return lines[offset:]


def _entry(value: Entry) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return {str(key): item for key, item in value.items()}
    if not value.strip():
        return {}
    try:
        parsed: Any = json.loads(value)
    except json.JSONDecodeError as error:
        raise HdError(f"invalid session entry: {error.msg}") from None
    if not isinstance(parsed, dict):
        return {}
    return {str(key): item for key, item in parsed.items()}


def _entries(values: Sequence[Entry]) -> list[dict[str, Any]]:
    return [_entry(value) for value in values]


def reply_text(
    entries: Sequence[Entry],
    kind: str = "pi",
    *,
    zcode_reply_fn: ZcodeReply | None = None,
) -> str:
    if kind == "zcode":
        return zcode_reply_fn(entries) if zcode_reply_fn is not None else ""
    message = ""
    if kind == "codex":
        found = False
        for record in _entries(entries):
            if record.get("type") != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "task_complete":
                continue
            value = payload.get("last_agent_message")
            if isinstance(value, str):
                message = value
                found = True
        return message if found else ""
    for record in _entries(entries):
        if record.get("type") != "message":
            continue
        body = record.get("message")
        if not isinstance(body, dict) or body.get("role") != "assistant":
            continue
        content = body.get("content")
        parts: list[str] = []
        if isinstance(content, list):
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "text":
                    continue
                text = item.get("text")
                parts.append(text if isinstance(text, str) else "")
        joined = "\n".join(parts)
        if joined:
            message = joined
    return message


def status_line(text: str) -> str:
    lines = text.splitlines()
    matched = [line for line in lines if STATUS_LINE.match(line)]
    if matched:
        return matched[-1]
    for line in reversed(lines):
        if STATUS_ANY.search(line):
            return line
    return ""


def reply_done(text: str) -> bool:
    line = status_line(text)
    lowered = line.lower()
    return bool(line) and ("done" in lowered or "готово" in lowered)


def reply_needs_decision(text: str) -> bool:
    return "needs_decision" in status_line(text).lower()


def reply_failed(text: str) -> bool:
    return bool(
        re.match(r"^\s*(?:[-*]\s*)?status\s*:\s*failed(?:\b|$)", status_line(text), re.IGNORECASE)
    )


def provider_error(
    entries: Sequence[Entry],
    kind: str = "pi",
    *,
    zcode_error_fn: ZcodeError | None = None,
) -> str:
    if kind == "zcode":
        return zcode_error_fn(entries) if zcode_error_fn is not None else ""
    if kind == "codex":
        payload: dict[str, Any] | None = None
        for record in _entries(entries):
            if record.get("type") != "event_msg":
                continue
            candidate = record.get("payload")
            if not isinstance(candidate, dict):
                continue
            if candidate.get("type") in ("error", "task_complete"):
                payload = candidate
        if payload is None or payload.get("type") != "error":
            return ""
        text = payload.get("message")
        return text if isinstance(text, str) else "unknown error"
    body: dict[str, Any] | None = None
    for record in _entries(entries):
        if record.get("type") != "message":
            continue
        candidate = record.get("message")
        if isinstance(candidate, dict) and candidate.get("role") == "assistant":
            body = candidate
    if body is None or body.get("stopReason") != "error":
        return ""
    error = body.get("errorMessage")
    return error if isinstance(error, str) else "unknown error"


def provider_errors(
    entries: Sequence[Entry],
    kind: str = "pi",
    *,
    zcode_error_fn: ZcodeError | None = None,
) -> list[str]:
    if kind == "zcode":
        error = zcode_error_fn(entries) if zcode_error_fn is not None else ""
        return [error] if error else []
    errors: list[str] = []
    for record in _entries(entries):
        if kind == "codex":
            if record.get("type") != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "error":
                continue
            message = payload.get("message")
            errors.append(message if isinstance(message, str) else "unknown error")
            continue
        if record.get("type") != "message":
            continue
        body = record.get("message")
        if not isinstance(body, dict) or body.get("role") != "assistant":
            continue
        if body.get("stopReason") != "error":
            continue
        detail = body.get("errorMessage")
        errors.append(detail if isinstance(detail, str) else "unknown error")
    return errors


def sanitize_provider_error(text: str) -> str:
    value = AUTH_SCHEME.sub(r"\1 [REDACTED]", text)
    value = CREDENTIAL_ASSIGNMENT.sub(r"\1\2[REDACTED]", value)
    value = API_TOKEN.sub("[REDACTED]", value)
    return URL_CREDENTIALS.sub("://[REDACTED]@", value)


def parse_timestamp(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        iso = value[:-1] + "+00:00" if value.endswith("Z") else value
        try:
            moment = datetime.fromisoformat(iso)
        except ValueError:
            return None
        return int(moment.timestamp())
    if isinstance(value, (int, float)):
        return int(value // 1000) if value >= 10**11 else int(value)
    return None


def error_ts(entries: Sequence[Entry], kind: str = "pi") -> int | None:
    if kind == "zcode":
        return None
    for record in reversed(_entries(entries)):
        if kind == "codex":
            if record.get("type") != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "error":
                continue
            return parse_timestamp(record.get("timestamp"))
        if record.get("type") != "message":
            continue
        body = record.get("message")
        if not isinstance(body, dict) or body.get("role") != "assistant":
            continue
        if body.get("stopReason") != "error":
            continue
        resolved = parse_timestamp(record.get("timestamp"))
        if resolved is None:
            resolved = parse_timestamp(body.get("timestamp"))
        return resolved
    return None


def reply_ts(entries: Sequence[Entry], kind: str = "pi") -> int | None:
    if kind == "zcode":
        return None
    for record in reversed(_entries(entries)):
        if kind == "codex":
            if record.get("type") != "event_msg":
                continue
            payload = record.get("payload")
            if not isinstance(payload, dict) or payload.get("type") != "task_complete":
                continue
            if not isinstance(payload.get("last_agent_message"), str):
                continue
            return parse_timestamp(record.get("timestamp"))
        if record.get("type") != "message":
            continue
        body = record.get("message")
        if not isinstance(body, dict) or body.get("role") != "assistant":
            continue
        content = body.get("content")
        parts: list[str] = []
        if isinstance(content, list):
            for item in content:
                if isinstance(item, dict) and item.get("type") == "text":
                    text = item.get("text")
                    if isinstance(text, str):
                        parts.append(text)
        if not "\n".join(parts):
            continue
        resolved = parse_timestamp(record.get("timestamp"))
        if resolved is None:
            resolved = parse_timestamp(body.get("timestamp"))
        return resolved
    return None
