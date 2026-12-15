from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any, Literal

from .errors import HdError
from .locks import _locked
from .transport import (
    Liveness,
    ProgressSink,
    ProgressSinkSpec,
    ProgressTarget,
    WorkerStatus,
)

SELECTOR_VARS: tuple[Literal["HC_TERMINAL_ID", "HERDR_WORKSPACE_ID"], ...] = (
    "HC_TERMINAL_ID",
    "HERDR_WORKSPACE_ID",
)
CLEAN_ENV_VARS = ("PATH", "HOME", "USER", "XDG_RUNTIME_DIR", "TMPDIR")
REMOTE_SHIM = Path(".local/state/herdr/gpui/bin/herdr-gpui")
ACTIVE_STATES = frozenset({"starting", "working", "blocked_ui"})
INACTIVE_STATES = frozenset({"idle", "dead"})
DEFAULT_TIMEOUT_S = 2.0


def _clean_env(
    env_var: str,
    value: str,
    base: Mapping[str, str] | None = None,
) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for name in CLEAN_ENV_VARS:
        resolved: str | None = None
        if base is not None:
            resolved = base.get(name)
        if resolved is None:
            resolved = os.environ.get(name)
        if resolved is not None:
            cleaned[name] = resolved
    if "PATH" not in cleaned:
        cleaned["PATH"] = os.environ.get("PATH", os.defpath)
    cleaned[env_var] = value
    return cleaned


def _sheprd_command(env: Mapping[str, str]) -> str | None:
    executable = shutil.which("sheprd", path=env.get("PATH", os.defpath))
    if executable is not None:
        return executable
    home = Path(env.get("HOME") or os.path.expanduser("~"))
    shim = home / REMOTE_SHIM
    if shim.is_file() and os.access(shim, os.X_OK):
        return str(shim)
    return None


def _run_sheprd(
    args: list[str],
    env_var: str,
    value: str,
    timeout_s: float,
    base: Mapping[str, str] | None = None,
) -> tuple[int, str] | None:
    env = _clean_env(env_var, value, base)
    executable = _sheprd_command(env)
    if executable is None:
        return None
    try:
        process = subprocess.Popen(
            [executable, *args[1:]],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            start_new_session=True,
        )
    except OSError:
        return None
    effective_timeout_s = max(0.0, min(timeout_s, DEFAULT_TIMEOUT_S))
    try:
        stdout, _stderr = process.communicate(timeout=effective_timeout_s)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            with contextlib.suppress(OSError):
                process.kill()
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()
        with contextlib.suppress(Exception):
            process.wait(timeout=0.2)
        return None
    except OSError:
        return None
    return process.returncode, stdout.decode("utf-8", errors="replace")


def resolve_progress_target(
    env: Mapping[str, str], *, timeout_s: float = DEFAULT_TIMEOUT_S
) -> ProgressTarget | None:
    selected_var: Literal["HC_TERMINAL_ID", "HERDR_WORKSPACE_ID"] | None = None
    selected_value = ""
    for var in SELECTOR_VARS:
        value = env.get(var, "")
        if value:
            selected_var = var
            selected_value = value
            break
    if selected_var is None:
        return None
    fallback_key = f"selector:{selected_var}:{selected_value}"
    result = _run_sheprd(
        ["sheprd", "progress", "status", "--json"],
        selected_var,
        selected_value,
        timeout_s,
        base=env,
    )
    if result is None:
        return ProgressTarget(selected_var, selected_value, fallback_key)
    returncode, stdout = result
    if returncode != 0:
        return ProgressTarget(selected_var, selected_value, fallback_key)
    try:
        data: Any = json.loads(stdout)
    except ValueError:
        return ProgressTarget(selected_var, selected_value, fallback_key)
    if not isinstance(data, dict):
        return ProgressTarget(selected_var, selected_value, fallback_key)
    host = data.get("host")
    workspace = data.get("workspace")
    if not isinstance(host, str) or not host:
        return ProgressTarget(selected_var, selected_value, fallback_key)
    if not isinstance(workspace, str) or not workspace:
        return ProgressTarget(selected_var, selected_value, fallback_key)
    workspace_key = f"sheprd:{host}:{workspace}"
    return ProgressTarget(selected_var, selected_value, workspace_key)


def _worker_key(run_dir: Path, name: str) -> str:
    digest = hashlib.sha256(str(run_dir).encode("utf-8")).hexdigest()[:12]
    return f"{digest}:{name}"


def _workspace_digest(workspace_key: str) -> str:
    return hashlib.sha256(workspace_key.encode("utf-8")).hexdigest()[:16]


def _sanitize_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    run_dir = raw.get("run_dir")
    name = raw.get("name")
    if not isinstance(run_dir, str) or not run_dir:
        return None
    if not isinstance(name, str) or not name:
        return None
    tool = raw.get("tool")
    state = raw.get("state")
    ctx = raw.get("ctx")
    started_at = raw.get("started_at")
    return {
        "run_dir": run_dir,
        "name": name,
        "tool": tool if isinstance(tool, str) else None,
        "state": state if isinstance(state, str) else "",
        "ctx": ctx if isinstance(ctx, str) else "",
        "started_at": float(started_at) if isinstance(started_at, (int, float)) else 0.0,
    }


def _label_for(entries: dict[str, dict[str, Any]]) -> str:
    ordered = sorted(
        entries.values(),
        key=lambda entry: (
            float(entry.get("started_at", 0.0)),
            str(entry.get("run_dir", "")),
            str(entry.get("name", "")),
        ),
    )
    count = len(ordered)
    if count == 1:
        entry = ordered[0]
        name = str(entry.get("name", ""))
        detail = entry.get("tool") or entry.get("state") or ""
        if detail:
            return f"hd: 1 running ({name} · {detail})"
        return f"hd: 1 running ({name})"
    names = ", ".join(str(entry.get("name", "")) for entry in ordered)
    return f"hd: {count} running ({names})"


class SheprdProgressSink:
    def __init__(
        self,
        run_root: Path,
        probe_fn: Callable[[Path, str], Liveness],
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        lock_timeout_s: float | None = None,
    ) -> None:
        self._run_root = Path(run_root)
        self._probe_fn = probe_fn
        self._timeout_s = timeout_s
        self._lock_timeout_s = (
            lock_timeout_s if lock_timeout_s is not None else max(1.0, timeout_s + 1.0)
        )

    def _workspace_dir(self, target: ProgressTarget) -> Path:
        return self._run_root / "_progress" / _workspace_digest(target.workspace_key)

    def _load_entries(self, state_path: Path) -> dict[str, dict[str, Any]]:
        try:
            text = state_path.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            return {}
        try:
            data: Any = json.loads(text)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        workers = data.get("workers")
        if not isinstance(workers, dict):
            return {}
        entries: dict[str, dict[str, Any]] = {}
        for key, raw in workers.items():
            if not isinstance(key, str):
                continue
            entry = _sanitize_entry(raw)
            if entry is not None:
                entries[key] = entry
        return entries

    def _persist_entries(
        self, target: ProgressTarget, state_path: Path, entries: dict[str, dict[str, Any]]
    ) -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"workspace_key": target.workspace_key, "workers": entries}
        tmp_path = state_path.with_name(f".state.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, state_path)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        self._apply(target, run_dir, name, status)

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None:
        self._apply(target, run_dir, name, None)

    def _apply(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        if target is None:
            return
        workspace_dir = self._workspace_dir(target)
        state_path = workspace_dir / "state.json"
        state_lock_path = workspace_dir / ".progress.flock"
        delivery_lock_path = workspace_dir / ".delivery.flock"
        try:
            with _locked(state_lock_path, "progress lock busy", self._lock_timeout_s):
                entries = self._load_entries(state_path)
                key = _worker_key(run_dir, name)
                if status is None or status.state in INACTIVE_STATES:
                    entries.pop(key, None)
                elif status.state in ACTIVE_STATES:
                    existing = entries.get(key)
                    started_at = (
                        float(existing["started_at"])
                        if existing is not None
                        and isinstance(existing.get("started_at"), (int, float))
                        else time.time()
                    )
                    entries[key] = {
                        "run_dir": str(run_dir),
                        "name": name,
                        "tool": status.tool,
                        "state": status.state,
                        "ctx": status.ctx,
                        "started_at": started_at,
                    }
                for other_key in list(entries.keys()):
                    entry = entries[other_key]
                    try:
                        liveness = self._probe_fn(
                            Path(str(entry.get("run_dir", ""))),
                            str(entry.get("name", "")),
                        )
                    except Exception:
                        liveness = "unknown"
                    if liveness == "dead":
                        del entries[other_key]
                self._persist_entries(target, state_path, entries)
        except HdError:
            return
        except OSError:
            return
        try:
            with _locked(delivery_lock_path, "progress lock busy", self._lock_timeout_s):
                with _locked(state_lock_path, "progress lock busy", self._lock_timeout_s):
                    entries = self._load_entries(state_path)
                if entries:
                    label = _label_for(entries)
                    _run_sheprd(
                        ["sheprd", "progress", "busy", "--label", label],
                        target.env_var,
                        target.value,
                        self._timeout_s,
                    )
                else:
                    _run_sheprd(
                        ["sheprd", "progress", "clear"],
                        target.env_var,
                        target.value,
                        self._timeout_s,
                    )
        except HdError:
            return
        except OSError:
            return


def create_sink(spec: ProgressSinkSpec, probe_fn: Callable[[Path, str], Liveness]) -> ProgressSink:
    return SheprdProgressSink(Path(spec.run_root), probe_fn=probe_fn)
