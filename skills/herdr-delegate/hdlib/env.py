from __future__ import annotations

import hashlib
import os
import re
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

from .errors import HdError
from .herdr import HerdrClient, json_field

UNSAFE_RUN_DIR_CHARS = re.compile(r"[^A-Za-z0-9]")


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


def pane_id(env: Mapping[str, str] | None = None) -> str:
    return environment(env).get("HERDR_PANE_ID", "")


def lead_tag(pane: str) -> str:
    return hashlib.md5(pane.encode()).hexdigest()[:4]


def target(name: str, env: Mapping[str, str] | None = None) -> str:
    return f"{name}-{lead_tag(pane_id(env))}"


def run_dir(env: Mapping[str, str] | None = None, *, create: bool = True) -> Path:
    path = run_root(env) / UNSAFE_RUN_DIR_CHARS.sub("_", pane_id(env))
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def notify_dir(env: Mapping[str, str] | None = None, *, create: bool = True) -> Path:
    path = run_root(env) / "notify"
    if create:
        path.mkdir(parents=True, exist_ok=True)
    return path


def notify_muted(env: Mapping[str, str] | None = None) -> bool:
    return environment(env).get("HD_NOTIFY", "").strip().lower() in ("off", "0", "false")


def worker_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    merged = dict(extra or {})
    merged["HD_WORKER"] = "1"
    return merged


def require_herdr_env(env: Mapping[str, str] | None = None) -> None:
    if environment(env).get("HERDR_ENV") != "1":
        raise HdError("not inside Herdr (HERDR_ENV!=1)")


def ps_ppid(pid: int) -> int | None:
    completed = subprocess.run(
        ["ps", "-o", "ppid=", "-p", str(pid)],
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    return int(raw) if raw.isdigit() else None


def _as_pid(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def in_own_pane(
    pane: str,
    client: HerdrClient,
    *,
    pid: int | None = None,
    ppid: Callable[[int], int | None] | None = None,
) -> bool:
    payload = client.pane_process_info(pane)
    shell_pid = _as_pid(json_field(payload, "result", "process_info", "shell_pid"))
    if shell_pid is None:
        return False
    lookup = ps_ppid if ppid is None else ppid
    current = os.getpid() if pid is None else pid
    while current > 1:
        if current == shell_pid:
            return True
        parent = lookup(current)
        if parent is None:
            return False
        current = parent
    return False
