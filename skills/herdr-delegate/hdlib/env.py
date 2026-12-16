from __future__ import annotations

import os
import re
from collections.abc import Mapping
from pathlib import Path

from .errors import HdError

HD_SESSION_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")


def environment(env: Mapping[str, str] | None = None) -> Mapping[str, str]:
    return os.environ if env is None else env


def skill_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def home(env: Mapping[str, str] | None = None) -> Path:
    source = environment(env)
    configured = source.get("HOME")
    return Path(configured) if configured else Path(os.path.expanduser("~"))


def run_root(env: Mapping[str, str] | None = None) -> Path:
    source = environment(env)
    cache = source.get("XDG_CACHE_HOME")
    base = Path(cache) if cache else home(source) / ".cache"
    return base / "herdr-delegate"


def _sanitize(value: str) -> str:
    return _UNSAFE_CHARS.sub("_", value)


def session_dir_name(env: Mapping[str, str] | None = None) -> str:
    source = environment(env)
    hd_session = source.get("HD_SESSION", "")
    if hd_session:
        if ".." in hd_session or not HD_SESSION_PATTERN.fullmatch(hd_session):
            raise HdError(
                f"invalid HD_SESSION {hd_session!r}: use 1-64 characters matching"
                " [A-Za-z0-9][A-Za-z0-9._-]* with no '..'"
            )
        return f"s_{hd_session}"
    terminal = source.get("HC_TERMINAL_ID", "")
    if terminal:
        return f"hc_{_sanitize(terminal)}"
    pane = source.get("HERDR_PANE_ID", "")
    if pane:
        return f"h1_{_sanitize(pane)}"
    raise HdError(
        "no hd session configured: set HD_SESSION=<id>"
        " (or HC_TERMINAL_ID / HERDR_PANE_ID) to scope hd state"
    )


def sessions_root(env: Mapping[str, str] | None = None) -> Path:
    return run_root(env) / "sessions"


def session_dirs(env: Mapping[str, str] | None = None) -> list[Path]:
    root = sessions_root(env)
    if not root.is_dir():
        return []
    return sorted(path for path in root.iterdir() if path.is_dir())


def run_dir(env: Mapping[str, str] | None = None, *, create: bool = True) -> Path:
    path = sessions_root(env) / session_dir_name(env)
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path
