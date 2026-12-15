from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_TIMEOUT_S = 1.0
_MAX_WALK = 64
_MAX_BODY = 256
_LEAD_EXES = frozenset({"node", "bun", "pi"})
_COMPLETE_SOUND = "/usr/share/sounds/freedesktop/stereo/complete.oga"
_MESSAGE_SOUND = "/usr/share/sounds/freedesktop/stereo/message.oga"
_ADDRESS_RE = re.compile(r"0x[0-9a-f]{1,16}\Z")
_PAIRS = frozenset(
    {
        ("Done", "normal"),
        ("Needs decision", "critical"),
        ("Blocked", "critical"),
    }
)


def _parse_stat(text: str, pid: int) -> tuple[int, int] | None:
    close = text.rfind(")")
    if close < 0:
        return None
    opening = text.find("(")
    if opening < 0 or opening > close:
        return None
    try:
        if int(text[:opening].strip()) != pid:
            return None
    except ValueError:
        return None
    rest = text[close + 1 :].split()
    if len(rest) <= 19:
        return None
    try:
        ppid = int(rest[1])
        start = int(rest[19])
    except ValueError:
        return None
    if ppid < 0 or start <= 0:
        return None
    return (ppid, start)


def _proc_stat(pid: int) -> tuple[int, int] | None:
    try:
        text = Path("/proc", str(pid), "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    return _parse_stat(text, pid)


def _proc_exe(pid: int) -> str | None:
    try:
        target = os.readlink(Path("/proc", str(pid), "exe"))
    except OSError:
        return None
    suffix = " (deleted)"
    if target.endswith(suffix):
        target = target[: -len(suffix)]
    name = Path(target).name
    return name or None


def _run(
    argv: list[str], *, capture: bool = False, env: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            stdout=subprocess.PIPE if capture else subprocess.DEVNULL,
            text=True,
            timeout=_TIMEOUT_S,
            env=dict(env) if env is not None else None,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _dnd_off() -> bool:
    result = _run(["omarchy-shell", "notifications", "isDnd"], capture=True)
    return result is not None and result.returncode == 0 and result.stdout.strip() == "off"


def _env_blocked() -> bool:
    env = os.environ
    if env.get("HERDR_ENV") == "1":
        return True
    if env.get("HERDR_PANE_ID"):
        return True
    if env.get("HD_WORKER") == "1":
        return True
    return env.get("HD_NOTIFY", "").strip().lower() in ("off", "0", "false")


def _client_address(foot_pid: int, expected: str | None = None) -> str | None:
    result = _run(["hyprctl", "clients", "-j"], capture=True)
    if result is None or result.returncode != 0:
        return None
    try:
        payload: Any = json.loads(result.stdout)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, list):
        return None
    matches: list[dict[str, Any]] = []
    for item in payload:
        if not isinstance(item, dict):
            return None
        pid: Any = item.get("pid")
        if type(pid) is int and pid == foot_pid:
            matches.append(item)
    if len(matches) != 1:
        return None
    found = matches[0]
    if found.get("mapped") is not True:
        return None
    address: Any = found.get("address")
    if not isinstance(address, str) or _ADDRESS_RE.fullmatch(address) is None:
        return None
    if expected is not None and address != expected:
        return None
    return address


def _identity_from(start_pid: int) -> tuple[int, int, int, int] | None:
    lead: tuple[int, int] | None = None
    seen: set[int] = set()
    current = start_pid
    for _step in range(_MAX_WALK):
        if current <= 1 or current in seen:
            return None
        seen.add(current)
        stat = _proc_stat(current)
        if stat is None:
            return None
        ppid, start = stat
        exe = _proc_exe(current)
        if exe is None:
            return None
        if exe == "foot":
            if lead is None or start <= 0:
                return None
            return (lead[0], lead[1], current, start)
        if lead is None and exe in _LEAD_EXES and start > 0:
            lead = (current, start)
        if ppid <= 0 or ppid == current:
            return None
        current = ppid
    return None


def _positive_token(value: str) -> int | None:
    if not value or len(value) > 20 or not value.isascii() or not value.isdigit():
        return None
    number = int(value)
    return number if number > 0 else None


def _callback(identity: tuple[int, int, int, int], address: str) -> list[str] | None:
    if not sys.executable:
        return None
    python = (
        sys.executable
        if Path(sys.executable).is_absolute()
        else str(Path(sys.executable).resolve())
    )
    lead_pid, lead_start, foot_pid, foot_start = identity
    return [
        python,
        "-I",
        str(Path(__file__).resolve()),
        "focus",
        str(lead_pid),
        str(lead_start),
        str(foot_pid),
        str(foot_start),
        address,
    ]


def _send_notify(args: list[str]) -> int:
    if len(args) != 7 or any(not isinstance(item, str) for item in args):
        return 1
    if args[:4] != ["notify-send", "-a", "hd", "-u"]:
        return 1
    urgency, title, body = args[4], args[5], args[6]
    if (title, urgency) not in _PAIRS:
        return 1
    if not body or len(body) > _MAX_BODY or body.startswith("-") or not body.isprintable():
        return 1
    if _env_blocked():
        return 1
    if not _dnd_off():
        return 1
    argv = ["omarchy-notification-send", "--app-name", "hd", "-u", urgency, title, body]
    identity = _identity_from(os.getpid())
    if identity is not None:
        address = _client_address(identity[2])
        if address is not None:
            callback = _callback(identity, address)
            if callback is not None:
                argv += ["--exec", *callback]
    card = _run(argv)
    if card is None or card.returncode != 0:
        return 1
    if _dnd_off():
        muted = _run(
            ["pactl", "get-sink-mute", "@DEFAULT_SINK@"],
            capture=True,
            env={**os.environ, "LC_ALL": "C"},
        )
        if muted is not None and muted.returncode == 0 and muted.stdout.strip() == "Mute: no":
            sound = _COMPLETE_SOUND if title == "Done" else _MESSAGE_SOUND
            _run(["pw-play", sound])
    return 0


def _focus(args: list[str]) -> int:
    if len(args) != 6 or any(not isinstance(item, str) for item in args):
        return 1
    lead_pid = _positive_token(args[1])
    lead_start = _positive_token(args[2])
    foot_pid = _positive_token(args[3])
    foot_start = _positive_token(args[4])
    address = args[5]
    if lead_pid is None or lead_start is None or foot_pid is None or foot_start is None:
        return 1
    if _ADDRESS_RE.fullmatch(address) is None:
        return 1
    claimed = (lead_pid, lead_start, foot_pid, foot_start)
    if _identity_from(lead_pid) != claimed:
        return 1
    if _client_address(foot_pid, expected=address) is None:
        return 1
    if _identity_from(lead_pid) != claimed:
        return 1
    dispatch = 'hl.dsp.focus({ window = "address:' + address + '" })'
    result = _run(["hyprctl", "dispatch", dispatch])
    return 0 if result is not None and result.returncode == 0 else 1


def main(args: list[str]) -> int:
    if not args or any(not isinstance(item, str) for item in args):
        return 1
    if not sys.platform.startswith("linux"):
        return 1
    if args[0] == "focus":
        return _focus(args)
    return _send_notify(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
