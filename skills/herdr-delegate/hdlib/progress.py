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
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Literal, cast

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
REMOTE_SHIM_TIMEOUT_S = 5.0
SELECTOR_CACHE_TTL_S = 300.0
DELIVERY_DEDUP_TTL_S = 600.0
DELIVERY_ATTEMPTS = 3
DELIVERY_LOG_LINES = 20
RETRYABLE_ACTIONS = frozenset({"done", "clear"})
MAX_LABEL_LEN = 24

DeliveryOutcome = Literal["delivered", "rejected", "abandoned"]

_ACTIVE_SINK = threading.local()


def _turn_tuple(value: Any) -> tuple[int, int] | None:
    if isinstance(value, (list, tuple)) and len(value) == 2:
        gen_value, turn_value = value
        if isinstance(gen_value, int) and isinstance(turn_value, int):
            return (gen_value, turn_value)
    return None


def _max_turn(*turns: tuple[int, int] | None) -> tuple[int, int] | None:
    present = [turn for turn in turns if turn is not None]
    if not present:
        return None
    return max(present)


def _entry_turn(entry: dict[str, Any] | None) -> tuple[int, int] | None:
    if entry is None:
        return None
    generation = entry.get("generation")
    turn_id = entry.get("turn_id")
    if isinstance(generation, int) and isinstance(turn_id, int):
        return (generation, turn_id)
    return None


def _read_worker_turn_watermark(run_dir: Path, name: str) -> tuple[int, int] | None:
    try:
        data: Any = json.loads((Path(run_dir) / f"{name}.meta.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    generation_value: Any = data.get("generation")
    generation = generation_value if isinstance(generation_value, int) else 0
    current_value: Any = data.get("current_turn_id")
    if isinstance(current_value, int) and current_value > 0:
        return (generation, current_value)
    next_value: Any = data.get("next_turn_id")
    if isinstance(next_value, int) and next_value > 1:
        return (generation, next_value - 1)
    return None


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


def _is_remote_shim(executable: str) -> bool:
    return executable.endswith(REMOTE_SHIM.as_posix())


def _process_group_alive(pgid: int) -> bool:
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate_process_group(process: subprocess.Popen[bytes], grace_s: float) -> None:
    try:
        os.killpg(process.pid, signal.SIGTERM)
    except OSError:
        with contextlib.suppress(OSError):
            process.terminate()
    deadline = time.monotonic() + max(0.0, grace_s)
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        if process.poll() is None:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                process.wait(timeout=min(0.02, remaining))
        if process.poll() is not None and not _process_group_alive(process.pid):
            break
        if process.poll() is not None:
            time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
    if process.poll() is None or _process_group_alive(process.pid):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            with contextlib.suppress(OSError, ValueError):
                process.kill()
        kill_deadline = time.monotonic() + 0.2
        while time.monotonic() < kill_deadline:
            remaining = kill_deadline - time.monotonic()
            if process.poll() is None:
                with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                    process.wait(timeout=min(0.02, remaining))
            if process.poll() is not None and not _process_group_alive(process.pid):
                break
            if process.poll() is not None:
                time.sleep(min(0.02, max(0.0, kill_deadline - time.monotonic())))


def _run_sheprd(
    args: list[str],
    env_var: str,
    value: str,
    timeout_s: float | None = None,
    base: Mapping[str, str] | None = None,
) -> tuple[int, str, str] | None:
    sink: Any = getattr(_ACTIVE_SINK, "sink", None)
    if sink is not None and sink._is_cancelled():
        return None
    env = _clean_env(env_var, value, base)
    executable = _sheprd_command(env)
    if executable is None:
        return None
    cap_s = REMOTE_SHIM_TIMEOUT_S if _is_remote_shim(executable) else DEFAULT_TIMEOUT_S
    effective_timeout_s = cap_s if timeout_s is None else max(0.0, min(timeout_s, cap_s))

    def _kill_and_reap(grace_s: float) -> None:
        _terminate_process_group(process, grace_s)

    def _close_streams() -> None:
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                with contextlib.suppress(OSError, ValueError):
                    stream.close()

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
    cancelled_at_start = False
    if sink is not None:
        cancelled_at_start = bool(sink._register_process(process))
    if cancelled_at_start:
        _kill_and_reap(0.3)
        if sink is not None:
            sink._unregister_process(process)
        _close_streams()
        return None
    try:
        stdout, stderr = process.communicate(timeout=effective_timeout_s)
    except subprocess.TimeoutExpired:
        _kill_and_reap(min(1.5, effective_timeout_s * 0.5))
        if sink is not None:
            sink._unregister_process(process)
        _close_streams()
        return None
    except OSError:
        if sink is not None:
            sink._unregister_process(process)
        _close_streams()
        return None
    if sink is not None:
        was_cancelled = bool(sink._process_was_cancelled(process)) or bool(sink._is_cancelled())
        sink._unregister_process(process)
        if was_cancelled:
            _close_streams()
            return None
    return (
        process.returncode,
        stdout.decode("utf-8", errors="replace"),
        stderr.decode("utf-8", errors="replace"),
    )


def _selector_digest(env_var: str, value: str) -> str:
    return hashlib.sha256(f"{env_var}={value}".encode()).hexdigest()[:16]


def _selector_cache_path(run_root: Path, env_var: str, value: str) -> Path:
    return run_root / "_progress" / "_selectors" / f"{_selector_digest(env_var, value)}.json"


def _read_selector_cache(path: Path, env_var: str, value: str) -> tuple[str, float] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    try:
        data: Any = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    workspace_key = data.get("workspace_key")
    if not isinstance(workspace_key, str) or not workspace_key.startswith("sheprd:"):
        return None
    if "env_var" in data and data.get("env_var") != env_var:
        return None
    if "value" in data and str(data.get("value")) != value:
        return None
    at_raw: Any = data.get("at", data.get("cached_at", data.get("ts", data.get("timestamp"))))
    at = float(at_raw) if isinstance(at_raw, (int, float)) else 0.0
    return workspace_key, at


def _load_selector_cache(run_root: Path, env_var: str, value: str) -> tuple[str, float] | None:
    specific = _selector_cache_path(run_root, env_var, value)
    cached = _read_selector_cache(specific, env_var, value)
    if cached is not None:
        return cached
    selectors_dir = run_root / "_progress" / "_selectors"
    try:
        candidates = sorted(selectors_dir.glob("*.json"))
    except OSError:
        return None
    for candidate in candidates:
        if candidate == specific:
            continue
        cached = _read_selector_cache(candidate, env_var, value)
        if cached is not None:
            return cached
    return None


def _write_selector_cache(run_root: Path, env_var: str, value: str, workspace_key: str) -> None:
    path = _selector_cache_path(run_root, env_var, value)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    lock_path = (
        run_root
        / "_progress"
        / _workspace_digest(f"selector:{env_var}:{value}")
        / ".progress.flock"
    )

    def write_cache() -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "env_var": env_var,
                "value": value,
                "workspace_key": workspace_key,
                "at": time.time(),
            }
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, path)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    try:
        with _locked(lock_path, "progress lock busy", 1.0):
            write_cache()
    except Exception:
        write_cache()


def resolve_progress_target(
    env: Mapping[str, str],
    *,
    timeout_s: float | None = None,
    run_root: Path | None = None,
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
    cached: tuple[str, float] | None = None
    if run_root is not None:
        cached = _load_selector_cache(Path(run_root), selected_var, selected_value)
        if cached is not None and time.time() - cached[1] < SELECTOR_CACHE_TTL_S:
            return ProgressTarget(selected_var, selected_value, cached[0])
    result = _run_sheprd(
        ["sheprd", "progress", "status", "--json"],
        selected_var,
        selected_value,
        timeout_s,
        base=env,
    )
    workspace_key: str | None = None
    if result is not None:
        returncode, stdout, _stderr = result
        if returncode == 0:
            try:
                data: Any = json.loads(stdout)
            except ValueError:
                data = None
            if isinstance(data, dict):
                host = data.get("host")
                workspace = data.get("workspace")
                if isinstance(host, str) and host and isinstance(workspace, str) and workspace:
                    workspace_key = f"sheprd:{host}:{workspace}"
    if workspace_key is not None:
        if run_root is not None:
            _write_selector_cache(Path(run_root), selected_var, selected_value, workspace_key)
        return ProgressTarget(selected_var, selected_value, workspace_key)
    if cached is not None:
        return ProgressTarget(selected_var, selected_value, cached[0])
    return ProgressTarget(selected_var, selected_value, fallback_key)


def resolve_cached_progress_target(
    env: Mapping[str, str],
    *,
    run_root: Path,
    run_dir: Path | None = None,
    name: str | None = None,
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
    cached = _load_selector_cache(Path(run_root), selected_var, selected_value)
    if cached is not None:
        return ProgressTarget(selected_var, selected_value, cached[0])
    if run_dir is not None and name is not None:
        try:
            meta_text = (Path(run_dir) / f"{name}.meta.json").read_text(encoding="utf-8")
            meta: Any = json.loads(meta_text)
            if isinstance(meta, dict):
                target_raw = meta.get("progress_target")
                if isinstance(target_raw, dict):
                    meta_target = ProgressTarget.from_dict(cast(dict[str, Any], target_raw))
                    if meta_target.env_var == selected_var and meta_target.value == selected_value:
                        return meta_target
        except Exception:
            pass
    return ProgressTarget(selected_var, selected_value, f"selector:{selected_var}:{selected_value}")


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
    owner = raw.get("owner")
    phase = raw.get("phase")
    entry: dict[str, Any] = {
        "run_dir": run_dir,
        "name": name,
        "tool": tool if isinstance(tool, str) else None,
        "state": state if isinstance(state, str) else "",
        "ctx": ctx if isinstance(ctx, str) else "",
        "started_at": float(started_at) if isinstance(started_at, (int, float)) else 0.0,
        "owner": owner if owner in ("holder", "gate") else "holder",
        "phase": phase if isinstance(phase, str) and phase else None,
    }
    generation_value = raw.get("generation")
    turn_value = raw.get("turn_id")
    if isinstance(generation_value, int) and isinstance(turn_value, int):
        entry["generation"] = generation_value
        entry["turn_id"] = turn_value
    return entry


def _ordered_entries(entries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        entries.values(),
        key=lambda entry: (
            float(entry.get("started_at", 0.0)),
            str(entry.get("run_dir", "")),
            str(entry.get("name", "")),
        ),
    )


def _truncate_name(name: str, prefix: str, suffix: str) -> str:
    label = f"{prefix}{name}{suffix}"
    if len(label) <= MAX_LABEL_LEN:
        return label
    avail = MAX_LABEL_LEN - len(prefix) - len(suffix) - 1
    if avail < 0:
        return label[: MAX_LABEL_LEN - 1] + "…"
    return f"{prefix}{name[:avail]}…{suffix}"


def _entry_tag(entry: dict[str, Any]) -> str:
    phase = entry.get("phase")
    if isinstance(phase, str) and phase:
        return phase
    tool = entry.get("tool")
    if isinstance(tool, str) and tool:
        return tool
    return "start" if entry.get("state") == "starting" else "think"


def _label_for(entries: dict[str, dict[str, Any]]) -> str:
    ordered = _ordered_entries(entries)
    count = len(ordered)
    if count == 0:
        return ""
    if count == 1:
        entry = ordered[0]
        name = str(entry.get("name", ""))
        state = str(entry.get("state", ""))
        phase = entry.get("phase")
        tool = entry.get("tool")
        if state == "blocked_ui":
            return _truncate_name(name, "! ", " · blocked")
        if isinstance(phase, str) and phase:
            return _truncate_name(name, "", f" · {phase}")
        if state == "starting":
            return _truncate_name(name, "", " · start")
        if isinstance(tool, str) and tool:
            return _truncate_name(name, "", f" · {tool}")
        return _truncate_name(name, "", " · think")
    blocked = [entry for entry in ordered if str(entry.get("state", "")) == "blocked_ui"]
    if blocked:
        blocked_name = str(blocked[0].get("name", ""))
        return _truncate_name(blocked_name, "! ", f" blocked (+{count - 1})")
    prefix = f"{count}× "
    tier1 = prefix + ", ".join(
        f"{str(entry.get('name', ''))}:{_entry_tag(entry)}" for entry in ordered
    )
    if len(tier1) <= MAX_LABEL_LEN:
        return tier1
    tier2 = prefix + ", ".join(str(entry.get("name", "")) for entry in ordered)
    if len(tier2) <= MAX_LABEL_LEN:
        return tier2
    names = [str(entry.get("name", "")) for entry in ordered]
    for keep in range(count - 1, 0, -1):
        candidate = prefix + ", ".join(names[:keep]) + f" +{count - keep}"
        if len(candidate) <= MAX_LABEL_LEN:
            return candidate
    return _truncate_name(names[0], prefix, f" +{count - 1}")


def _terminal_delivery(name: str, outcome: str) -> tuple[str, str | None]:
    if outcome == "ok":
        return "done", _truncate_name(name, "", " · ok")
    if outcome in ("fail", "err", "exit", "decide"):
        return "failed", _truncate_name(name, "", f" · {outcome}")
    return "clear", None


class SheprdProgressSink:
    def __init__(
        self,
        run_root: Path,
        probe_fn: Callable[[Path, str], Liveness],
        *,
        timeout_s: float | None = None,
        lock_timeout_s: float | None = None,
        deadline: float | None = None,
    ) -> None:
        self._run_root = Path(run_root)
        self._probe_fn = probe_fn
        self._timeout_s = timeout_s
        self._deadline = deadline
        if lock_timeout_s is not None:
            self._lock_timeout_s = lock_timeout_s
        elif timeout_s is None:
            self._lock_timeout_s = REMOTE_SHIM_TIMEOUT_S + 2.0
        else:
            self._lock_timeout_s = max(1.0, timeout_s + 1.0)
        self._cancel_event = threading.Event()
        self._active_lock = threading.Lock()
        self._active_processes: set[subprocess.Popen[bytes]] = set()
        self._cancelled_pids: set[int] = set()

    def _is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _register_process(self, process: subprocess.Popen[bytes]) -> bool:
        with self._active_lock:
            self._active_processes.add(process)
            return self._cancel_event.is_set() or process.pid in self._cancelled_pids

    def _unregister_process(self, process: subprocess.Popen[bytes]) -> None:
        with self._active_lock:
            self._active_processes.discard(process)

    def _process_was_cancelled(self, process: subprocess.Popen[bytes]) -> bool:
        with self._active_lock:
            return process.pid in self._cancelled_pids

    def cancel_in_flight(self) -> None:
        with self._active_lock:
            processes = list(self._active_processes)
            for process in processes:
                self._cancelled_pids.add(process.pid)
        for process in processes:
            _terminate_process_group(process, 0.3)

    def cancel(self) -> None:
        self._cancel_event.set()
        self.cancel_in_flight()

    def _lock_budget(self) -> float:
        if self._deadline is None:
            return self._lock_timeout_s
        rem = self._deadline - time.monotonic()
        if rem <= 0.02:
            raise HdError("progress deadline exceeded")
        return min(self._lock_timeout_s, rem)

    def _workspace_dir(self, target: ProgressTarget) -> Path:
        return self._run_root / "_progress" / _workspace_digest(target.workspace_key)

    @staticmethod
    def _parse_state_text(
        text: str,
    ) -> tuple[
        dict[str, dict[str, Any]], dict[str, Any] | None, str | None, dict[str, tuple[int, int]]
    ]:
        try:
            data: Any = json.loads(text)
        except ValueError:
            return {}, None, None, {}
        if not isinstance(data, dict):
            return {}, None, None, {}
        entries: dict[str, dict[str, Any]] = {}
        workers = data.get("workers")
        if isinstance(workers, dict):
            for key, raw in workers.items():
                if not isinstance(key, str):
                    continue
                entry = _sanitize_entry(raw)
                if entry is not None:
                    entries[key] = entry
        terminal_raw: Any = data.get("terminal")
        terminal: dict[str, Any] | None = None
        if isinstance(terminal_raw, dict) and isinstance(terminal_raw.get("action"), str):
            label_raw: Any = terminal_raw.get("label")
            terminal = {
                "action": terminal_raw["action"],
                "label": label_raw if isinstance(label_raw, str) else None,
            }
        imported_raw: Any = data.get("imported_selector_digest")
        imported = imported_raw if isinstance(imported_raw, str) else None
        completed_turns: dict[str, tuple[int, int]] = {}
        completed_raw: Any = data.get("completed_turns")
        if isinstance(completed_raw, dict):
            for completed_key, completed_value in completed_raw.items():
                if not isinstance(completed_key, str):
                    continue
                parsed_completed = _turn_tuple(completed_value)
                if parsed_completed is not None:
                    completed_turns[completed_key] = parsed_completed
        return entries, terminal, imported, completed_turns

    def _load_state(
        self, state_path: Path
    ) -> tuple[
        dict[str, dict[str, Any]], dict[str, Any] | None, str | None, dict[str, tuple[int, int]]
    ]:
        try:
            text = state_path.read_text(encoding="utf-8")
        except (FileNotFoundError, UnicodeDecodeError):
            return {}, None, None, {}
        return self._parse_state_text(text)

    def _load_imported_selector_digest(self, state_path: Path) -> str | None:
        try:
            _entries, _terminal, imported, _completed = self._load_state(state_path)
        except OSError:
            return None
        return imported

    @staticmethod
    def _selector_file_digest(selector_state_path: Path) -> str | None:
        try:
            data = selector_state_path.read_bytes()
        except OSError:
            return None
        return hashlib.sha256(data).hexdigest()

    @staticmethod
    def _migrated_to_from_bytes(data_bytes: bytes) -> str | None:
        try:
            text = data_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return None
        try:
            data: Any = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        migrated: Any = data.get("migrated_to")
        if isinstance(migrated, str) and migrated.startswith("sheprd:"):
            return migrated
        return None

    def _load_entries(self, state_path: Path) -> dict[str, dict[str, Any]]:
        entries, _terminal, _imported, _completed = self._load_state(state_path)
        return entries

    def _selector_migrated_to(self, selector_state_path: Path) -> str | None:
        try:
            text = selector_state_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        try:
            data: Any = json.loads(text)
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        migrated: Any = data.get("migrated_to")
        if isinstance(migrated, str) and migrated.startswith("sheprd:"):
            return migrated
        return None

    def _persist_entries(
        self,
        target: ProgressTarget,
        state_path: Path,
        entries: dict[str, dict[str, Any]],
        terminal: dict[str, Any] | None = None,
        imported_selector_digest: str | None = None,
        completed_turns: Mapping[str, tuple[int, int] | list[int]] | None = None,
    ) -> None:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        serialized_completed: dict[str, list[int]] = {}
        if completed_turns:
            for completed_key, completed_value in completed_turns.items():
                parsed_completed = _turn_tuple(completed_value)
                if parsed_completed is not None:
                    serialized_completed[completed_key] = [parsed_completed[0], parsed_completed[1]]
        payload: dict[str, Any] = {
            "workspace_key": target.workspace_key,
            "workers": entries,
            "terminal": terminal,
            "imported_selector_digest": imported_selector_digest,
            "completed_turns": serialized_completed,
        }
        tmp_path = state_path.with_name(f".state.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, state_path)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def _write_selector_migrated(
        self,
        selector_target: ProgressTarget,
        selector_state_path: Path,
        migrated_to: str,
    ) -> None:
        selector_state_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "workspace_key": selector_target.workspace_key,
            "migrated_to": migrated_to,
            "workers": {},
            "terminal": None,
        }
        tmp_path = selector_state_path.with_name(
            f".state.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, selector_state_path)
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)

    def _selector_target(self, target: ProgressTarget) -> ProgressTarget:
        return ProgressTarget(
            target.env_var, target.value, f"selector:{target.env_var}:{target.value}"
        )

    def _effective_target(self, target: ProgressTarget) -> ProgressTarget:
        if not target.workspace_key.startswith("selector:"):
            return target
        cached = _load_selector_cache(self._run_root, target.env_var, target.value)
        if cached is None:
            return target
        return ProgressTarget(target.env_var, target.value, cached[0])

    def _load_delivered(self, delivered_path: Path) -> dict[str, Any]:
        try:
            text = delivered_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return {}
        try:
            data: Any = json.loads(text)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def _delivery_decision(
        self, entries: dict[str, dict[str, Any]], terminal: dict[str, Any] | None
    ) -> tuple[str, str | None]:
        if entries:
            return "busy", _label_for(entries)
        if terminal is not None:
            label_raw: Any = terminal.get("label")
            return str(terminal["action"]), label_raw if isinstance(label_raw, str) else None
        return "clear", None

    def _deliver(
        self, workspace_dir: Path, target: ProgressTarget, action: str, label: str | None
    ) -> DeliveryOutcome:
        if self._cancel_event.is_set():
            return "abandoned"
        effective_timeout_s: float | None = self._timeout_s
        if self._deadline is not None:
            rem = self._deadline - time.monotonic()
            if rem <= 0.02:
                return "abandoned"
            effective_timeout_s = rem / 1.5
            if self._timeout_s is not None:
                effective_timeout_s = min(self._timeout_s, effective_timeout_s)
        delivered_path = workspace_dir / "delivered.json"
        delivered = self._load_delivered(delivered_path)
        at_raw: Any = delivered.get("at")
        if (
            delivered.get("action") == action
            and delivered.get("label") == label
            and isinstance(at_raw, (int, float))
            and time.time() - float(at_raw) < DELIVERY_DEDUP_TTL_S
        ):
            return "delivered"
        args = ["sheprd", "progress", action]
        if label is not None:
            args += ["--label", label]
        _ACTIVE_SINK.sink = self
        try:
            result = _run_sheprd(args, target.env_var, target.value, effective_timeout_s)
        finally:
            _ACTIVE_SINK.sink = None
        if result is None:
            self._record_failed_delivery(workspace_dir, action, label, "timeout", None, "")
            return "abandoned"
        returncode, _stdout, stderr = result
        if returncode != 0:
            self._record_failed_delivery(
                workspace_dir, action, label, "refused", returncode, stderr
            )
            return "rejected"
        payload = {"action": action, "label": label, "at": time.time()}
        tmp_path = delivered_path.with_name(f".delivered.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            delivered_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_path, delivered_path)
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                tmp_path.unlink(missing_ok=True)
        return "delivered"

    def _record_failed_delivery(
        self,
        workspace_dir: Path,
        action: str,
        label: str | None,
        outcome: str,
        returncode: int | None,
        stderr: str,
    ) -> None:
        detail = " ".join(stderr.split())[:400]
        code = "rc=-" if returncode is None else f"rc={returncode}"
        line = (
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {action} {code}"
            f" outcome={outcome} label={label!r} stderr={detail!r}"
        )
        log_path = workspace_dir / "delivery.log"
        try:
            existing = (
                log_path.read_text(encoding="utf-8").splitlines() if log_path.is_file() else []
            )
            kept = (existing + [line])[-DELIVERY_LOG_LINES:]
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("\n".join(kept) + "\n", encoding="utf-8")
        except OSError:
            return

    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        self._apply(target, run_dir, name, status=status, operation="refresh")

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None:
        self._apply(target, run_dir, name, operation="clear")

    def set_phase(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        phase: str,
        *,
        owner: str = "holder",
    ) -> None:
        self._apply(target, run_dir, name, operation="set_phase", phase=phase, owner=owner)

    def finish_worker(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        outcome: str,
        *,
        owner: str = "holder",
        generation: int | None = None,
        turn_id: int | None = None,
    ) -> None:
        self._apply(
            target,
            run_dir,
            name,
            operation="finish",
            outcome=outcome,
            owner=owner,
            generation=generation,
            turn_id=turn_id,
        )

    def _apply(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None = None,
        *,
        operation: str = "refresh",
        phase: str | None = None,
        outcome: str | None = None,
        owner: str = "holder",
        generation: int | None = None,
        turn_id: int | None = None,
    ) -> None:
        if target is None:
            return
        forced_target: ProgressTarget | None = None
        effective_target = target
        workspace_dir = self._workspace_dir(target)
        state_path = workspace_dir / "state.json"
        completed = False
        for _attempt in range(3):
            effective_target = forced_target or self._effective_target(target)
            workspace_dir = self._workspace_dir(effective_target)
            state_path = workspace_dir / "state.json"
            selector_target = self._selector_target(effective_target)
            selector_dir = self._workspace_dir(selector_target)
            selector_state_path = selector_dir / "state.json"
            lock_paths = [workspace_dir / ".progress.flock"]
            if selector_dir != workspace_dir:
                lock_paths.append(selector_dir / ".progress.flock")
            ordered_lock_paths = sorted(lock_paths, key=lambda path: str(path))
            retry = False
            try:
                with ExitStack() as stack:
                    for lock_path in ordered_lock_paths:
                        stack.enter_context(
                            _locked(lock_path, "progress lock busy", self._lock_budget())
                        )
                    if effective_target.workspace_key.startswith("selector:"):
                        upgraded = self._effective_target(target)
                        migrated_to = (
                            self._selector_migrated_to(selector_state_path)
                            if selector_state_path.is_file()
                            else None
                        )
                        canonical_key: str | None = None
                        if migrated_to is not None:
                            canonical_key = migrated_to
                        elif upgraded.workspace_key.startswith("sheprd:"):
                            canonical_key = upgraded.workspace_key
                        if canonical_key is not None:
                            forced_target = ProgressTarget(
                                target.env_var, target.value, canonical_key
                            )
                            retry = True
                    if retry:
                        completed = False
                    else:
                        (
                            entries,
                            existing_terminal,
                            existing_imported,
                            completed_turns,
                        ) = self._load_state(state_path)
                        next_imported_digest = existing_imported
                        had_selector_file = (
                            selector_dir != workspace_dir and selector_state_path.is_file()
                        )
                        selector_migrated_already = False
                        if had_selector_file:
                            try:
                                selector_bytes = selector_state_path.read_bytes()
                            except OSError:
                                selector_bytes = None
                            if selector_bytes is None:
                                had_selector_file = False
                            else:
                                selector_migrated_already = (
                                    self._migrated_to_from_bytes(selector_bytes) is not None
                                )
                                if not selector_migrated_already:
                                    selector_digest = hashlib.sha256(selector_bytes).hexdigest()
                                    if selector_digest != existing_imported:
                                        try:
                                            selector_text = selector_bytes.decode("utf-8")
                                        except UnicodeDecodeError:
                                            selector_text = ""
                                        (
                                            selector_entries,
                                            selector_terminal,
                                            _selector_imported,
                                            selector_completed,
                                        ) = self._parse_state_text(selector_text)
                                        for (
                                            entry_key,
                                            selector_entry,
                                        ) in selector_entries.items():
                                            entries.setdefault(entry_key, selector_entry)
                                        for (
                                            completed_key,
                                            completed_value,
                                        ) in selector_completed.items():
                                            previous_completed = completed_turns.get(completed_key)
                                            if (
                                                previous_completed is None
                                                or completed_value > previous_completed
                                            ):
                                                completed_turns[completed_key] = completed_value
                                        if (
                                            existing_terminal is None
                                            and selector_terminal is not None
                                        ):
                                            existing_terminal = selector_terminal
                                        next_imported_digest = selector_digest
                        key = _worker_key(run_dir, name)
                        existing = entries.get(key)
                        had_entry = existing is not None
                        existing_owner = "holder"
                        if existing is not None:
                            owner_raw = existing.get("owner")
                            existing_owner = owner_raw if isinstance(owner_raw, str) else "holder"
                        active_refresh = (
                            operation == "refresh"
                            and status is not None
                            and status.state in ACTIVE_STATES
                        )
                        completed_turn = completed_turns.get(key)
                        existing_turn = _entry_turn(existing)
                        incoming_turn: tuple[int, int] | None = None
                        if (
                            operation == "refresh"
                            and status is not None
                            and status.turn_id is not None
                        ):
                            incoming_turn = (status.generation, status.turn_id)
                        elif (
                            operation == "finish" and generation is not None and turn_id is not None
                        ):
                            incoming_turn = (generation, turn_id)
                        turn_guarded = False
                        if owner == "holder" and incoming_turn is not None:
                            if completed_turn is not None and incoming_turn <= completed_turn:
                                if operation == "finish":
                                    turn_guarded = True
                                else:
                                    return
                            if (
                                operation == "refresh"
                                and active_refresh
                                and existing is not None
                                and existing_turn is not None
                            ):
                                if incoming_turn < existing_turn:
                                    return
                                if existing_owner == "gate" and incoming_turn <= existing_turn:
                                    turn_guarded = True
                        guarded = (
                            owner == "holder"
                            and had_entry
                            and existing_owner == "gate"
                            and operation in ("refresh", "clear", "finish")
                            and not active_refresh
                        ) or turn_guarded
                        if operation == "refresh":
                            if status is None or status.state in INACTIVE_STATES:
                                if not guarded:
                                    entries.pop(key, None)
                            elif status.state in ACTIVE_STATES and not guarded:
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
                                    "owner": "holder",
                                    "phase": None,
                                }
                                entry_turn = incoming_turn or existing_turn
                                if entry_turn is not None:
                                    entries[key]["generation"] = entry_turn[0]
                                    entries[key]["turn_id"] = entry_turn[1]
                        elif operation == "clear":
                            if not guarded:
                                entries.pop(key, None)
                        elif operation == "set_phase":
                            started_at = (
                                float(existing["started_at"])
                                if existing is not None
                                and isinstance(existing.get("started_at"), (int, float))
                                else time.time()
                            )
                            existing_state = (
                                str(existing.get("state", "")) if existing is not None else ""
                            )
                            existing_tool = existing.get("tool") if existing is not None else None
                            existing_ctx = (
                                str(existing.get("ctx", "")) if existing is not None else ""
                            )
                            gate_turn: tuple[int, int] | None = None
                            if owner == "gate":
                                gate_turn = _max_turn(
                                    existing_turn,
                                    _read_worker_turn_watermark(run_dir, name),
                                )
                            entries[key] = {
                                "run_dir": str(run_dir),
                                "name": name,
                                "tool": existing_tool if isinstance(existing_tool, str) else None,
                                "state": existing_state
                                if existing_state in ACTIVE_STATES
                                else "working",
                                "ctx": existing_ctx,
                                "started_at": started_at,
                                "owner": owner if owner in ("holder", "gate") else "holder",
                                "phase": phase,
                            }
                            phase_turn = gate_turn or existing_turn
                            if phase_turn is not None:
                                entries[key]["generation"] = phase_turn[0]
                                entries[key]["turn_id"] = phase_turn[1]
                        elif operation == "finish" and not guarded:
                            entries.pop(key, None)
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
                        terminal: dict[str, Any] | None
                        if entries:
                            terminal = None
                        elif operation == "finish":
                            if guarded:
                                terminal = existing_terminal
                            elif not had_entry and owner == "holder":
                                if incoming_turn is not None and (
                                    completed_turn is None or incoming_turn > completed_turn
                                ):
                                    act, lbl = _terminal_delivery(name, outcome or "clear")
                                    terminal = {"action": act, "label": lbl}
                                else:
                                    terminal = existing_terminal
                            else:
                                act, lbl = _terminal_delivery(name, outcome or "clear")
                                terminal = {"action": act, "label": lbl}
                        elif operation in ("clear", "refresh") and not guarded:
                            if had_entry or existing_terminal is None:
                                terminal = {"action": "clear", "label": None}
                            else:
                                terminal = existing_terminal
                        else:
                            terminal = existing_terminal
                        if operation == "finish" and not guarded:
                            if owner == "gate":
                                finish_turn = _max_turn(
                                    existing_turn,
                                    _read_worker_turn_watermark(run_dir, name),
                                    incoming_turn,
                                )
                            else:
                                finish_turn = incoming_turn or existing_turn
                            if finish_turn is not None and (
                                completed_turn is None or finish_turn > completed_turn
                            ):
                                completed_turns[key] = finish_turn
                        self._persist_entries(
                            effective_target,
                            state_path,
                            entries,
                            terminal,
                            next_imported_digest,
                            completed_turns=completed_turns,
                        )
                        if had_selector_file and not selector_migrated_already:
                            with contextlib.suppress(OSError):
                                self._write_selector_migrated(
                                    selector_target,
                                    selector_state_path,
                                    effective_target.workspace_key,
                                )
                        completed = True
            except HdError:
                return
            except OSError:
                return
            if not retry:
                break
        if not completed:
            return
        delivery: DeliveryOutcome = "abandoned"
        switch_count = 0
        delivery_attempts = 0
        for _delivery_attempt in range(DELIVERY_ATTEMPTS + 1):
            selector_target = self._selector_target(effective_target)
            selector_dir = self._workspace_dir(selector_target)
            selector_state_path = selector_dir / "state.json"
            delivery_lock_paths = [workspace_dir / ".delivery.flock"]
            if selector_dir != workspace_dir:
                delivery_lock_paths.append(selector_dir / ".delivery.flock")
            ordered_delivery_lock_paths = sorted(delivery_lock_paths, key=lambda path: str(path))
            switched = False
            retryable = False
            try:
                with ExitStack() as delivery_stack:
                    for delivery_lock_path in ordered_delivery_lock_paths:
                        delivery_stack.enter_context(
                            _locked(delivery_lock_path, "progress lock busy", self._lock_budget())
                        )
                    if effective_target.workspace_key.startswith("selector:"):
                        with _locked(
                            workspace_dir / ".progress.flock",
                            "progress lock busy",
                            self._lock_budget(),
                        ):
                            upgraded = self._effective_target(target)
                            migrated_to = (
                                self._selector_migrated_to(selector_state_path)
                                if selector_state_path.is_file()
                                else None
                            )
                            canonical_key = None
                            if migrated_to is not None:
                                canonical_key = migrated_to
                            elif upgraded.workspace_key.startswith("sheprd:"):
                                canonical_target = ProgressTarget(
                                    target.env_var, target.value, upgraded.workspace_key
                                )
                                canonical_state_path = (
                                    self._workspace_dir(canonical_target) / "state.json"
                                )
                                imported = self._load_imported_selector_digest(canonical_state_path)
                                current_digest = self._selector_file_digest(selector_state_path)
                                if (
                                    imported is not None
                                    and current_digest is not None
                                    and imported == current_digest
                                ):
                                    canonical_key = upgraded.workspace_key
                            if canonical_key is not None:
                                effective_target = ProgressTarget(
                                    target.env_var, target.value, canonical_key
                                )
                                workspace_dir = self._workspace_dir(effective_target)
                                state_path = workspace_dir / "state.json"
                                switched = True
                            else:
                                (
                                    current_entries,
                                    current_terminal,
                                    _current_imported,
                                    _current_completed,
                                ) = self._load_state(state_path)
                        if not switched:
                            action, label = self._delivery_decision(
                                current_entries, current_terminal
                            )
                            retryable = action in RETRYABLE_ACTIONS and self._deadline is None
                            delivery = self._deliver(workspace_dir, effective_target, action, label)
                    else:
                        with _locked(
                            workspace_dir / ".progress.flock",
                            "progress lock busy",
                            self._lock_budget(),
                        ):
                            (
                                current_entries,
                                current_terminal,
                                _current_imported,
                                _current_completed,
                            ) = self._load_state(state_path)
                        action, label = self._delivery_decision(current_entries, current_terminal)
                        retryable = action in RETRYABLE_ACTIONS and self._deadline is None
                        delivery = self._deliver(workspace_dir, effective_target, action, label)
            except HdError:
                return
            except OSError:
                return
            if switched:
                switch_count += 1
                if switch_count > 1:
                    break
                continue
            delivery_attempts += 1
            if delivery == "delivered" or not retryable or delivery_attempts >= DELIVERY_ATTEMPTS:
                break


def _unknown_probe(_run_dir: Path, _name: str) -> Liveness:
    return "unknown"


def report_phase(
    run_root: Path,
    target: ProgressTarget | None,
    run_dir: Path,
    name: str,
    phase: str,
    *,
    owner: str = "gate",
    probe_fn: Callable[[Path, str], Liveness] | None = None,
    timeout_s: float | None = None,
    lock_timeout_s: float | None = None,
    deadline: float | None = None,
) -> None:
    if target is None:
        return
    try:
        sink = SheprdProgressSink(
            Path(run_root),
            probe_fn=probe_fn or _unknown_probe,
            timeout_s=timeout_s,
            lock_timeout_s=lock_timeout_s,
            deadline=deadline,
        )
        sink.set_phase(target, Path(run_dir), name, phase, owner=owner)
    except Exception:
        return


def report_outcome(
    run_root: Path,
    target: ProgressTarget | None,
    run_dir: Path,
    name: str,
    outcome: str,
    *,
    owner: str = "gate",
    probe_fn: Callable[[Path, str], Liveness] | None = None,
    timeout_s: float | None = None,
    lock_timeout_s: float | None = None,
    deadline: float | None = None,
) -> None:
    if target is None:
        return
    try:
        sink = SheprdProgressSink(
            Path(run_root),
            probe_fn=probe_fn or _unknown_probe,
            timeout_s=timeout_s,
            lock_timeout_s=lock_timeout_s,
            deadline=deadline,
        )
        sink.finish_worker(target, Path(run_dir), name, outcome, owner=owner)
    except Exception:
        return


def create_sink(spec: ProgressSinkSpec, probe_fn: Callable[[Path, str], Liveness]) -> ProgressSink:
    return SheprdProgressSink(Path(spec.run_root), probe_fn=probe_fn)
