from __future__ import annotations

import errno
import fcntl
import hashlib
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, Literal, cast

from .errors import HdError
from .locks import _locked
from .transport import (
    BlockedUi,
    Liveness,
    ProgressSink,
    ProgressSinkSpec,
    ProgressTarget,
    TurnResult,
    WorkerLaunch,
    WorkerState,
    WorkerStatus,
    make_progress_sink,
)

STRIP_ENV_VARS = (
    "HERDR_ENV",
    "HERDR_SOCKET_PATH",
    "HERDR_PANE_ID",
    "HERDR_WORKSPACE_ID",
    "HERDR_TAB_ID",
    "HC_TERMINAL_ID",
    "HD_SESSION",
)
DIALOG_METHODS = frozenset({"select", "confirm", "input", "editor"})
SOCK_PATH_LIMIT = 96
DEFAULT_STARTUP_TIMEOUT_S = 10.0
DEFAULT_STOP_TIMEOUT_S = 5.0
DEFAULT_LOCK_TIMEOUT_S = 10.0

_PidState = Literal["alive", "dead", "unknown", "absent"]
_LOCAL_HOLDERS: dict[tuple[str, str, int], subprocess.Popen[bytes]] = {}
_LOCAL_HOLDERS_LOCK = threading.Lock()


class _CorruptMeta(Exception):
    pass


def _getuid() -> int:
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return 0
    return cast(int, getuid())


def _absolute(path: Path) -> Path:
    return Path(os.path.abspath(str(path)))


def _validate_name(name: str) -> None:
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
        raise HdError(f"invalid worker name: {name!r}")


def _meta_path(run_dir: Path, name: str) -> Path:
    return _absolute(run_dir) / f"{name}.meta.json"


def _turn_path(run_dir: Path, name: str) -> Path:
    return _absolute(run_dir) / f"{name}.turn.json"


def _log_path(run_dir: Path, name: str) -> Path:
    return _absolute(run_dir) / f"{name}.rpc.log"


def _lock_path(run_dir: Path, name: str) -> Path:
    return _absolute(run_dir) / f"{name}.lock"


def _launch_path(run_dir: Path, name: str) -> Path:
    return _absolute(run_dir) / f"{name}.launch.json"


def _socket_path(run_dir: Path, name: str) -> Path:
    run = _absolute(run_dir)
    direct = run / f"{name}.rpc.sock"
    if len(str(direct).encode("utf-8")) <= SOCK_PATH_LIMIT:
        return direct
    digest = hashlib.sha256(str(run).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"hd-s-{_getuid()}" / digest / f"{name}.rpc.sock"


def _check_private_dir(path: Path) -> None:
    try:
        stat = path.lstat()
    except FileNotFoundError:
        return
    except OSError as error:
        raise HdError(f"cannot inspect directory {path}: {error}") from error
    if path.is_symlink():
        raise HdError(f"refusing symlinked directory: {path}")
    if not path.is_dir():
        raise HdError(f"not a directory: {path}")
    if hasattr(os, "getuid") and stat.st_uid != _getuid():
        raise HdError(f"foreign-owned directory: {path}")


def _ensure_private_dir(path: Path) -> Path:
    _check_private_dir(path)
    if not path.exists():
        path.mkdir(parents=True, mode=0o700)
    else:
        _check_private_dir(path)
    try:
        os.chmod(path, 0o700)
    except OSError as error:
        raise HdError(f"cannot set private permissions on {path}: {error}") from error
    _check_private_dir(path)
    return path


def _ensure_dir(path: Path) -> Path:
    if path.is_symlink():
        raise HdError(f"refusing symlinked directory: {path}")
    if path.exists():
        if not path.is_dir():
            raise HdError(f"not a directory: {path}")
        if hasattr(os, "getuid"):
            try:
                owner = path.lstat().st_uid
            except OSError as error:
                raise HdError(f"cannot inspect directory {path}: {error}") from error
            if owner != _getuid():
                raise HdError(f"foreign-owned directory: {path}")
        return path
    path.mkdir(parents=True, mode=0o700)
    with suppress(OSError):
        os.chmod(path, 0o700)
    return path


def _private_touch(path: Path) -> None:
    if path.is_symlink():
        raise HdError(f"refusing symlinked file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _atomic_write_json(path: Path, data: Mapping[str, Any]) -> None:
    if path.is_symlink():
        raise HdError(f"refusing symlinked file: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}.{time.time_ns()}.{uuid.uuid4().hex[:8]}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(json.dumps(dict(data), ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        with suppress(OSError):
            os.chmod(path, 0o600)
    finally:
        if fd >= 0:
            os.close(fd)
        with suppress(OSError):
            tmp.unlink()


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise _CorruptMeta(str(error)) from error
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _CorruptMeta(str(error)) from error
    if not isinstance(parsed, dict):
        raise _CorruptMeta("json value is not an object")
    return cast(dict[str, Any], parsed)


def _read_meta(run_dir: Path, name: str) -> dict[str, Any] | None:
    path = _meta_path(run_dir, name)
    try:
        return _read_json_file(path)
    except FileNotFoundError:
        return None


def _meta_generation(meta: Mapping[str, Any] | None) -> int:
    if meta is None:
        return 0
    value = meta.get("generation")
    if isinstance(value, int):
        return value
    return 0


def _counters_path(run_dir: Path, name: str) -> Path:
    return _absolute(run_dir) / f"{name}.counters.json"


def _read_counters(run_dir: Path, name: str) -> tuple[int, int]:
    try:
        data = _read_json_file(_counters_path(run_dir, name))
    except (FileNotFoundError, _CorruptMeta):
        return (0, 1)
    generation = data.get("generation")
    next_turn_id = data.get("next_turn_id")
    return (
        generation if isinstance(generation, int) and generation > 0 else 0,
        next_turn_id if isinstance(next_turn_id, int) and next_turn_id > 0 else 1,
    )


def _record_counters(run_dir: Path, name: str, generation: int, next_turn_id: int) -> None:
    existing_generation, existing_next = _read_counters(run_dir, name)
    if generation < existing_generation:
        return
    if generation == existing_generation and next_turn_id < existing_next:
        next_turn_id = existing_next
    try:
        _atomic_write_json(
            _counters_path(run_dir, name),
            {"generation": generation, "next_turn_id": max(1, next_turn_id)},
        )
    except (HdError, OSError):
        return


def _record_counters_from_meta(run_dir: Path, name: str, meta: Mapping[str, Any]) -> None:
    generation = _meta_generation(meta)
    next_value = meta.get("next_turn_id")
    next_turn_id = next_value if isinstance(next_value, int) and next_value > 0 else 1
    if generation > 0:
        _record_counters(run_dir, name, generation, next_turn_id)


def _meta_int(meta: Mapping[str, Any], key: str) -> int | None:
    value = meta.get(key)
    if isinstance(value, int):
        return value
    return None


def _meta_str(meta: Mapping[str, Any], key: str) -> str | None:
    value = meta.get(key)
    if isinstance(value, str):
        return value
    return None


def _blocked_from_dict(data: Any) -> BlockedUi | None:
    if not isinstance(data, dict):
        return None
    try:
        timeout_value = data.get("timeout_ms")
        timeout_ms: int | None = None
        if isinstance(timeout_value, int):
            timeout_ms = timeout_value
        elif isinstance(timeout_value, float):
            timeout_ms = int(timeout_value)
        return BlockedUi(
            id=str(data.get("id", "")),
            method=str(data.get("method", "")),
            title=str(data.get("title", "")),
            timeout_ms=timeout_ms,
        )
    except (TypeError, ValueError):
        return None


def _blocked_to_dict(blocked: BlockedUi | None) -> dict[str, Any] | None:
    if blocked is None:
        return None
    return {
        "id": blocked.id,
        "method": blocked.method,
        "title": blocked.title,
        "timeout_ms": blocked.timeout_ms,
    }


def _turn_to_dict(result: TurnResult) -> dict[str, Any]:
    return {
        "turn_id": result.turn_id,
        "generation": result.generation,
        "status": result.status,
        "text": result.text,
        "error": result.error,
        "ctx": result.ctx,
        "blocked_ui": _blocked_to_dict(result.blocked_ui),
        "session_file": result.session_file,
    }


def _turn_from_dict(data: Mapping[str, Any]) -> TurnResult:
    status_value = str(data.get("status", "local_error"))
    allowed = ("done", "provider_error", "local_error", "blocked_ui", "cancelled", "worker_exited")
    status = cast(Any, status_value if status_value in allowed else "local_error")
    turn_id = data.get("turn_id")
    generation = data.get("generation")
    error_value = data.get("error")
    session_value = data.get("session_file")
    return TurnResult(
        turn_id=turn_id if isinstance(turn_id, int) else 0,
        generation=generation if isinstance(generation, int) else 0,
        status=status,
        text=str(data.get("text", "")),
        error=None if error_value is None else str(error_value),
        ctx=str(data.get("ctx", "")),
        blocked_ui=_blocked_from_dict(data.get("blocked_ui")),
        session_file=None if session_value is None else str(session_value),
    )


def _read_turn_file(run_dir: Path, name: str) -> TurnResult | None:
    path = _turn_path(run_dir, name)
    try:
        data = _read_json_file(path)
    except (FileNotFoundError, _CorruptMeta):
        return None
    return _turn_from_dict(data)


def _identity_of(pid: int) -> tuple[_PidState, str, str]:
    proc = Path("/proc")
    if proc.is_dir():
        stat_path = proc / str(pid) / "stat"
        try:
            raw_stat = stat_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ("dead", "", "")
        except (PermissionError, OSError):
            return ("unknown", "", "")
        close = raw_stat.rfind(")")
        if close < 0:
            return ("unknown", "", "")
        fields = raw_stat[close + 1 :].strip().split()
        if len(fields) < 20:
            return ("unknown", "", "")
        state = fields[0]
        if state in ("Z", "X", "x"):
            return ("dead", "", "")
        starttime = fields[19]
        try:
            raw_cmd = (proc / str(pid) / "cmdline").read_bytes()
        except FileNotFoundError:
            return ("dead", "", "")
        except (PermissionError, OSError):
            return ("unknown", "", "")
        cmdline = raw_cmd.decode("utf-8", errors="replace").replace("\0", " ").strip()
        return ("alive", starttime, cmdline)
    try:
        completed = subprocess.run(
            ["ps", "-o", "lstart=,command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return ("unknown", "", "")
    if completed.returncode != 0 or not completed.stdout.strip():
        return ("dead", "", "")
    line = completed.stdout.strip()
    parts = line.split(None, 5)
    if len(parts) < 6:
        return ("unknown", "", "")
    starttime = " ".join(parts[:5])
    return ("alive", starttime, parts[5])


def _pid_state(
    pid: int | None,
    recorded_start: str | None,
    recorded_cmd: str | None,
) -> _PidState:
    if pid is None:
        return "absent"
    if pid <= 0:
        return "dead"
    state, starttime, cmdline = _identity_of(pid)
    if state != "alive":
        return state
    if recorded_start and starttime != recorded_start:
        return "dead"
    if (
        recorded_cmd
        and cmdline != recorded_cmd
        and recorded_cmd not in cmdline
        and cmdline not in recorded_cmd
    ):
        return "dead"
    return "alive"


def _pid_states_from_meta(meta: Mapping[str, Any]) -> tuple[_PidState, _PidState]:
    holder_state = _pid_state(
        _meta_int(meta, "holder_pid"),
        _meta_str(meta, "holder_starttime"),
        _meta_str(meta, "holder_cmd"),
    )
    pi_state = _pid_state(
        _meta_int(meta, "pi_pid"),
        _meta_str(meta, "pi_starttime"),
        _meta_str(meta, "pi_cmd"),
    )
    return holder_state, pi_state


def _cmdline_of(pid: int) -> str:
    proc = Path("/proc")
    if proc.is_dir():
        try:
            return (
                (proc / str(pid) / "cmdline")
                .read_bytes()
                .decode("utf-8", errors="replace")
                .replace("\0", " ")
                .strip()
            )
        except OSError:
            return ""
    try:
        completed = subprocess.run(
            ["ps", "-o", "command=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
        )
        return completed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _session_orphan_pids(session_file: str) -> list[int]:
    if not session_file:
        return []
    found: list[int] = []
    proc = Path("/proc")
    if proc.is_dir():
        try:
            entries = list(proc.iterdir())
        except OSError:
            return []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid == os.getpid():
                continue
            try:
                raw = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            tokens = [item.decode("utf-8", errors="replace") for item in raw.split(b"\0") if item]
            if session_file not in tokens:
                continue
            ok = False
            for index, token in enumerate(tokens):
                if token == "--mode" and index + 1 < len(tokens) and tokens[index + 1] == "rpc":
                    ok = True
                if token == "--mode=rpc":
                    ok = True
            if ok:
                found.append(pid)
        return sorted(found)
    try:
        completed = subprocess.run(
            ["ps", "-axo", "pid=,command="], capture_output=True, text=True, timeout=3
        )
    except (OSError, subprocess.SubprocessError):
        return []
    for line in completed.stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        head, _, rest = stripped.partition(" ")
        try:
            pid = int(head)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        if session_file in rest and "--mode" in rest and "rpc" in rest:
            found.append(pid)
    return sorted(found)


def _terminate_pid(
    pid: int,
    recorded_start: str | None,
    recorded_cmd: str | None,
    timeout_s: float,
    *,
    session_file: str | None = None,
) -> bool:
    def confirmed_dead() -> bool:
        if session_file is not None:
            cmdline = _cmdline_of(pid)
            if session_file in cmdline.split():
                return False
            state, _, _ = _identity_of(pid)
            return state == "dead"
        return _pid_state(pid, recorded_start, recorded_cmd) == "dead"

    def is_alive() -> bool | None:
        if session_file is not None:
            cmdline = _cmdline_of(pid)
            if session_file in cmdline.split():
                return True
            state, _, _ = _identity_of(pid)
            if state == "dead":
                return False
            return None
        state = _pid_state(pid, recorded_start, recorded_cmd)
        if state == "alive":
            return True
        if state == "dead":
            return False
        return None

    alive = is_alive()
    if alive is False:
        return True
    if alive is None:
        return False
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    while time.monotonic() < deadline:
        if confirmed_dead() or is_alive() is False:
            return True
        time.sleep(0.02)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except (PermissionError, OSError):
        return False
    deadline = time.monotonic() + max(0.0, timeout_s)
    while time.monotonic() < deadline:
        if confirmed_dead() or is_alive() is False:
            return True
        time.sleep(0.02)
    return confirmed_dead() or is_alive() is False


@contextmanager
def _worker_lock(run_dir: Path, name: str, timeout_s: float) -> Iterator[Path]:
    run = _absolute(run_dir)
    _ensure_private_dir(run)
    lock_file = run / f"{name}.lock"
    if lock_file.is_symlink():
        raise HdError(f"refusing symlinked lock file: {lock_file}")
    fd = os.open(lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    with _locked(lock_file, f"worker {name} is busy", timeout_s) as locked:
        yield locked


def _lock_held(run_dir: Path, name: str) -> bool:
    lock_file = _lock_path(run_dir, name)
    if lock_file.is_symlink():
        return True
    try:
        fd = os.open(lock_file, os.O_RDWR)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        except OSError:
            return True
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _socket_from_meta(meta: Mapping[str, Any] | None, run_dir: Path, name: str) -> Path:
    if meta is not None:
        value = meta.get("sock_path")
        if isinstance(value, str) and value:
            return Path(value)
    return _socket_path(run_dir, name)


def _ping_socket(sock_path: Path, timeout_s: float = 0.4) -> tuple[str, int | None]:
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except OSError:
        return ("error", None)
    try:
        client.settimeout(timeout_s)
        try:
            client.connect(str(sock_path))
        except FileNotFoundError:
            return ("missing", None)
        except ConnectionRefusedError:
            return ("refused", None)
        except PermissionError:
            return ("permission", None)
        except socket.timeout:
            return ("timeout", None)
        except OSError as error:
            if error.errno == errno.ECONNREFUSED:
                return ("refused", None)
            if error.errno in (errno.EACCES, errno.EPERM):
                return ("permission", None)
            if error.errno == errno.ENOENT:
                return ("missing", None)
            if error.errno == errno.ETIMEDOUT:
                return ("timeout", None)
            return ("error", None)
        try:
            payload = json.dumps({"op": "ping"}, ensure_ascii=False).encode("utf-8") + b"\n"
            client.sendall(payload)
            client.settimeout(timeout_s)
            chunks = bytearray()
            while b"\n" not in chunks:
                chunk = client.recv(65536)
                if not chunk:
                    break
                chunks += chunk
                if len(chunks) > 1024 * 1024:
                    break
        except socket.timeout:
            return ("timeout", None)
        except PermissionError:
            return ("permission", None)
        except OSError:
            return ("error", None)
        line, _, _ = bytes(chunks).partition(b"\n")
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            return ("error", None)
        try:
            parsed = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return ("error", None)
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            return ("error", None)
        generation = parsed.get("generation")
        return ("ok", generation if isinstance(generation, int) else None)
    finally:
        with suppress(OSError):
            client.close()


def _request_socket(
    sock_path: Path, payload: Mapping[str, Any], timeout_s: float
) -> dict[str, Any]:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(timeout_s)
        client.connect(str(sock_path))
        client.sendall(json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") + b"\n")
        chunks = bytearray()
        while b"\n" not in chunks:
            chunk = client.recv(65536)
            if not chunk:
                break
            chunks += chunk
            if len(chunks) > 16 * 1024 * 1024:
                break
    except socket.timeout as error:
        raise HdError(f"timed out talking to worker at {sock_path}") from error
    except OSError as error:
        raise HdError(f"cannot talk to worker at {sock_path}: {error}") from error
    finally:
        with suppress(OSError):
            client.close()
    line, _, _ = bytes(chunks).partition(b"\n")
    if line.endswith(b"\r"):
        line = line[:-1]
    if not line.strip():
        raise HdError(f"empty response from worker at {sock_path}")
    try:
        parsed = json.loads(line.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise HdError(f"invalid response from worker at {sock_path}") from error
    if not isinstance(parsed, dict):
        raise HdError(f"invalid response from worker at {sock_path}")
    return cast(dict[str, Any], parsed)


def _cleanup_if_generation(run_dir: Path, name: str, generation: int) -> bool:
    try:
        meta = _read_meta(run_dir, name)
    except _CorruptMeta:
        return False
    if meta is None:
        return False
    if _meta_generation(meta) != generation:
        return False
    sock_path = _socket_from_meta(meta, run_dir, name)
    for path in (sock_path, _meta_path(run_dir, name), _launch_path(run_dir, name)):
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass
    return True


def _error_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(value)


def _extract_message_text(message: Any) -> str:
    if isinstance(message, str):
        return message
    if not isinstance(message, dict):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text_value = item.get("text")
                if isinstance(text_value, str):
                    parts.append(text_value)
                elif item.get("type") == "text" and isinstance(item.get("content"), str):
                    parts.append(str(item["content"]))
        if parts:
            return "".join(parts)
    text_value = message.get("text")
    if isinstance(text_value, str):
        return text_value
    return ""


def _register_local_holder(
    run_dir: Path, name: str, generation: int, process: subprocess.Popen[bytes]
) -> None:
    with _LOCAL_HOLDERS_LOCK:
        _LOCAL_HOLDERS[(str(_absolute(run_dir)), name, generation)] = process


def _local_holder(run_dir: Path, name: str, generation: int) -> subprocess.Popen[bytes] | None:
    with _LOCAL_HOLDERS_LOCK:
        return _LOCAL_HOLDERS.get((str(_absolute(run_dir)), name, generation))


def _forget_local_holder(run_dir: Path, name: str, generation: int) -> None:
    with _LOCAL_HOLDERS_LOCK:
        _LOCAL_HOLDERS.pop((str(_absolute(run_dir)), name, generation), None)


def _poll_local_holder(run_dir: Path, name: str, generation: int) -> int | None:
    process = _local_holder(run_dir, name, generation)
    if process is None:
        return None
    return process.poll()


class _RpcWaitHandle:
    def __init__(
        self,
        transport: RpcTransport,
        run_dir: Path,
        name: str,
        turn_id: int,
        generation: int,
    ) -> None:
        self._transport = transport
        self._run_dir = _absolute(run_dir)
        self._name = name
        self._turn_id = turn_id
        self._generation = generation
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def wait(self, timeout_s: float | None = None) -> TurnResult | None:
        deadline = None if timeout_s is None else time.monotonic() + max(0.0, timeout_s)
        while True:
            if self._cancelled.is_set():
                return None
            result = _read_turn_file(self._run_dir, self._name)
            if (
                result is not None
                and result.turn_id == self._turn_id
                and (self._generation == 0 or result.generation == self._generation)
                and result.status != "blocked_ui"
            ):
                return result
            remaining: float | None = None
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
            meta: dict[str, Any] | None
            try:
                meta = _read_meta(self._run_dir, self._name)
            except _CorruptMeta:
                meta = None
            generation = self._generation
            meta_generation = _meta_generation(meta) if meta is not None else 0
            if meta_generation:
                generation = meta_generation
            if (
                result is not None
                and result.turn_id == self._turn_id
                and (generation == 0 or result.generation == generation)
                and result.status != "blocked_ui"
            ):
                return result
            sock_path = _socket_from_meta(meta, self._run_dir, self._name)
            chunk = 0.4
            if remaining is not None:
                chunk = min(chunk, max(0.05, remaining))
            response: dict[str, Any] | None = None
            try:
                response = _request_socket(
                    sock_path,
                    {"op": "wait", "turn_id": self._turn_id, "timeout_s": chunk},
                    timeout_s=chunk + 2.0,
                )
            except HdError:
                response = None
            if self._cancelled.is_set():
                return None
            if response is not None and response.get("ok"):
                kind = str(response.get("kind", ""))
                raw_result = response.get("result")
                if isinstance(raw_result, dict):
                    candidate = _turn_from_dict(cast(dict[str, Any], raw_result))
                    if candidate.turn_id == self._turn_id:
                        return candidate
                if kind == "terminal":
                    again = _read_turn_file(self._run_dir, self._name)
                    if again is not None and again.turn_id == self._turn_id:
                        return again
            else:
                result2 = _read_turn_file(self._run_dir, self._name)
                if (
                    result2 is not None
                    and result2.turn_id == self._turn_id
                    and (generation == 0 or result2.generation == generation)
                ):
                    return result2
                liveness = self._transport.probe(self._run_dir, self._name)
                if liveness == "dead":
                    again = _read_turn_file(self._run_dir, self._name)
                    if (
                        again is not None
                        and again.turn_id == self._turn_id
                        and (generation == 0 or again.generation == generation)
                    ):
                        return again
                    session_file: str | None = None
                    if meta is not None:
                        session_file = _meta_str(meta, "session_file")
                    ctx = ""
                    if meta is not None:
                        ctx = str(meta.get("ctx") or "")
                    return TurnResult(
                        turn_id=self._turn_id,
                        generation=generation,
                        status="worker_exited",
                        text=str(meta.get("text") or "") if meta is not None else "",
                        error="worker exited",
                        ctx=ctx,
                        blocked_ui=None,
                        session_file=session_file,
                    )
            if deadline is not None and time.monotonic() >= deadline:
                result3 = _read_turn_file(self._run_dir, self._name)
                if result3 is not None and result3.turn_id == self._turn_id:
                    return result3
                return None
            if self._cancelled.is_set():
                return None
            time.sleep(0.02)


class RpcTransport:
    def __init__(
        self,
        startup_timeout_s: float = DEFAULT_STARTUP_TIMEOUT_S,
        stop_timeout_s: float = DEFAULT_STOP_TIMEOUT_S,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
        startup_timeout: float | None = None,
        stop_timeout: float | None = None,
    ) -> None:
        self._startup_timeout_s = float(
            startup_timeout_s if startup_timeout is None else startup_timeout
        )
        self._stop_timeout_s = float(stop_timeout_s if stop_timeout is None else stop_timeout)
        self._lock_timeout_s = float(lock_timeout_s)

    def probe(self, run_dir: Path, name: str) -> Liveness:
        _validate_name(name)
        run = _absolute(run_dir)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta:
            return "unknown"
        if meta is None:
            if _lock_held(run, name):
                return "unknown"
            return "dead"
        generation = _meta_generation(meta)
        if generation == 0 and meta.get("generation") is not None:
            return "unknown"
        holder_state, pi_state = _pid_states_from_meta(meta)
        sock_path = _socket_from_meta(meta, run, name)
        ping_kind, ping_generation = _ping_socket(sock_path)
        if ping_kind == "ok":
            if ping_generation is None or ping_generation == generation:
                return "alive"
            return "unknown"
        if ping_kind in ("timeout", "permission"):
            return "unknown"
        if _lock_held(run, name):
            return "unknown"
        if holder_state == "alive":
            return "unknown"
        if pi_state == "alive":
            return "alive"
        if holder_state == "unknown" or pi_state == "unknown":
            return "unknown"
        state = str(meta.get("state", ""))
        if state == "starting":
            if _meta_int(meta, "pi_pid") is None:
                return "unknown"
            if pi_state == "dead":
                return "dead"
            return "unknown"
        return "dead"

    def status(self, run_dir: Path, name: str) -> WorkerStatus:
        _validate_name(name)
        run = _absolute(run_dir)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta:
            return WorkerStatus(
                name=name,
                liveness="unknown",
                state="unknown",
                tool=None,
                ctx="",
                session_file=None,
                generation=0,
                blocked_ui=None,
            )
        if meta is None:
            liveness = self.probe(run, name)
            return WorkerStatus(
                name=name,
                liveness=liveness,
                state="unknown" if liveness == "unknown" else "dead",
                tool=None,
                ctx="",
                session_file=None,
                generation=0,
                blocked_ui=None,
            )
        liveness = self.probe(run, name)
        raw_state = str(meta.get("state", "unknown"))
        allowed_states = ("starting", "idle", "working", "blocked_ui", "dead", "unknown")
        meta_state = cast(WorkerState, raw_state if raw_state in allowed_states else "unknown")
        if liveness == "dead":
            state: WorkerState = "dead"
        elif liveness == "unknown":
            state = "unknown"
        else:
            state = meta_state
        tool_value = meta.get("tool")
        return WorkerStatus(
            name=name,
            liveness=liveness,
            state=state,
            tool=None if tool_value is None else str(tool_value),
            ctx=str(meta.get("ctx") or ""),
            session_file=_meta_str(meta, "session_file"),
            generation=_meta_generation(meta),
            blocked_ui=_blocked_from_dict(meta.get("blocked_ui")),
        )

    def peek(self, run_dir: Path, name: str, lines: int) -> str:
        _validate_name(name)
        if lines <= 0:
            return ""
        run = _absolute(run_dir)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta:
            meta = None
        result = _read_turn_file(run, name)
        pieces: list[str] = []
        tool_value: Any = None
        text_value = ""
        if meta is not None:
            tool_value = meta.get("tool") or meta.get("last_tool")
            text_value = str(meta.get("text") or "")
        if not text_value and result is not None:
            text_value = result.text
            if tool_value is None and result.ctx:
                tool_value = result.ctx.split(":")[0].strip() or None
        if tool_value:
            pieces.append(str(tool_value))
        if text_value:
            pieces.extend(text_value.split("\n"))
        blocked_source = None
        if meta is not None:
            blocked_source = _blocked_from_dict(meta.get("blocked_ui"))
        if blocked_source is None and result is not None:
            blocked_source = result.blocked_ui
        if blocked_source is not None:
            pieces.append(f"blocked_ui {blocked_source.method} {blocked_source.id}".strip())
        if pieces:
            return "\n".join(pieces[-lines:])
        log_file = _log_path(run, name)
        try:
            raw = log_file.read_bytes()
        except OSError:
            raw = b""
        if not raw:
            return ""
        decoded_lines: list[str] = []
        for part in raw.split(b"\n"):
            if part.endswith(b"\r"):
                part = part[:-1]
            decoded_lines.append(part.decode("utf-8", errors="replace"))
        while decoded_lines and decoded_lines[-1] == "":
            decoded_lines.pop()
        return "\n".join(decoded_lines[-lines:])

    def spawn(self, launch: WorkerLaunch) -> WorkerStatus:
        _validate_name(launch.name)
        run_dir = _absolute(launch.run_dir)
        name = launch.name
        _ensure_private_dir(run_dir)
        _ensure_dir(_absolute(launch.session_dir))
        _ensure_dir(_absolute(launch.cwd))
        sock_path = _socket_path(run_dir, name)
        generation = 0
        session_file: Path
        with _worker_lock(run_dir, name, self._lock_timeout_s):
            old_meta: dict[str, Any] | None
            try:
                old_meta = _read_meta(run_dir, name)
            except _CorruptMeta as error:
                raise HdError(f"corrupt metadata for {name}: {error}") from error
            stored_generation, stored_next_turn_id = _read_counters(run_dir, name)
            old_generation = 0
            initial_next_turn_id = stored_next_turn_id
            if old_meta is not None:
                old_generation = _meta_generation(old_meta)
                if old_generation == 0 and old_meta.get("generation") is not None:
                    raise HdError(f"corrupt metadata for {name}")
                old_sock = _socket_from_meta(old_meta, run_dir, name)
                ping_kind, ping_generation = _ping_socket(old_sock)
                if ping_kind == "ok" and (
                    ping_generation is None or ping_generation == old_generation
                ):
                    raise HdError(f"worker {name} is already running")
                holder_state, pi_state = _pid_states_from_meta(old_meta)
                if holder_state == "alive":
                    raise HdError(f"worker {name} is already running")
                if holder_state == "unknown":
                    raise HdError(f"cannot verify worker {name} holder identity")
                self._clear_worker_quietly(old_meta, run_dir, name)
                self._reap_stale_locked(run_dir, name, old_meta)
                old_next_value = old_meta.get("next_turn_id")
                if isinstance(old_next_value, int) and old_next_value > 0:
                    initial_next_turn_id = max(initial_next_turn_id, old_next_value)
                generation = max(old_generation, stored_generation) + 1
            else:
                generation = stored_generation + 1
            if launch.resume_session is not None:
                session_file = _absolute(launch.resume_session)
                if session_file.is_symlink():
                    raise HdError(f"refusing symlinked session file: {session_file}")
                _ensure_dir(session_file.parent)
                _private_touch(session_file)
            else:
                session_dir = _absolute(launch.session_dir)
                _ensure_dir(session_dir)
                token = uuid.uuid4().hex[:8]
                session_file = session_dir / f"{name}-{generation}-{token}.jsonl"
                _private_touch(session_file)
            sock_parent = sock_path.parent
            _ensure_private_dir(sock_parent)
            if sock_parent != run_dir:
                _ensure_private_dir(sock_parent.parent)
                _ensure_private_dir(sock_parent)
            _private_touch(_log_path(run_dir, name))
            with suppress(FileNotFoundError):
                _turn_path(run_dir, name).unlink()
            with suppress(FileNotFoundError):
                sock_path.unlink()
            progress_target = (
                None if launch.progress_target is None else launch.progress_target.to_dict()
            )
            meta: dict[str, Any] = {
                "state": "starting",
                "holder_pid": None,
                "holder_starttime": None,
                "holder_cmd": None,
                "pi_pid": None,
                "pi_starttime": None,
                "pi_cmd": None,
                "pi_pgid": None,
                "generation": generation,
                "sock_path": str(sock_path),
                "session_file": str(session_file),
                "cwd": str(_absolute(launch.cwd)),
                "progress_target": progress_target,
                "progress_sink": launch.progress_sink.to_dict(),
                "next_turn_id": initial_next_turn_id,
                "current_turn_id": None,
                "tool": None,
                "last_tool": None,
                "ctx": "",
                "blocked_ui": None,
                "text": "",
                "prompt_text": "",
                "startup_timeout_s": self._startup_timeout_s,
                "stop_timeout_s": self._stop_timeout_s,
            }
            launch_config: dict[str, Any] = {
                "generation": generation,
                "sock_path": str(sock_path),
                "session_file": str(session_file),
                "startup_timeout_s": self._startup_timeout_s,
                "stop_timeout_s": self._stop_timeout_s,
                "launch": {
                    "run_dir": str(run_dir),
                    "name": name,
                    "cwd": str(_absolute(launch.cwd)),
                    "model": launch.model,
                    "thinking": launch.thinking,
                    "tools": list(launch.tools),
                    "system_prompts": [str(_absolute(item)) for item in launch.system_prompts],
                    "extensions": [str(_absolute(item)) for item in launch.extensions],
                    "session_dir": str(_absolute(launch.session_dir)),
                    "resume_session": (
                        None
                        if launch.resume_session is None
                        else str(_absolute(launch.resume_session))
                    ),
                    "extra_env": [[key, value] for key, value in launch.extra_env],
                    "progress_target": progress_target,
                    "progress_sink": launch.progress_sink.to_dict(),
                },
            }
            _record_counters(run_dir, name, generation, initial_next_turn_id)
            _atomic_write_json(_launch_path(run_dir, name), launch_config)
            _atomic_write_json(_meta_path(run_dir, name), meta)
            skill_root = Path(__file__).resolve().parents[1]
            holder_env = dict(os.environ)
            existing_pythonpath = holder_env.get("PYTHONPATH", "")
            holder_env["PYTHONPATH"] = str(skill_root) + (
                os.pathsep + existing_pythonpath if existing_pythonpath else ""
            )
            try:
                holder_process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "hdlib.pi_rpc",
                        str(run_dir),
                        name,
                        str(generation),
                        str(_launch_path(run_dir, name)),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    cwd=str(_absolute(launch.cwd)),
                    env=holder_env,
                    start_new_session=True,
                )
            except OSError as error:
                _cleanup_if_generation(run_dir, name, generation)
                raise HdError(f"cannot start holder for {name}: {error}") from error
            _register_local_holder(run_dir, name, generation, holder_process)
            _, holder_start, holder_cmd = _identity_of(holder_process.pid)
            meta["holder_pid"] = holder_process.pid
            meta["holder_starttime"] = holder_start or None
            meta["holder_cmd"] = holder_cmd or None
            _atomic_write_json(_meta_path(run_dir, name), meta)
        deadline = time.monotonic() + self._startup_timeout_s + self._stop_timeout_s + 3.0
        while True:
            try:
                current = _read_meta(run_dir, name)
            except _CorruptMeta:
                current = None
            if current is not None and _meta_generation(current) == generation:
                state_value = str(current.get("state", ""))
                if state_value in ("idle", "working", "blocked_ui"):
                    return self.status(run_dir, name)
                if state_value == "dead":
                    raise HdError(f"worker {name} failed to start")
            holder_exit = _poll_local_holder(run_dir, name, generation)
            if holder_exit is not None:
                for _ in range(5):
                    try:
                        after = _read_meta(run_dir, name)
                    except _CorruptMeta:
                        after = None
                    if after is None:
                        break
                    if _meta_generation(after) != generation:
                        break
                    if str(after.get("state", "")) in ("idle", "working", "blocked_ui"):
                        return self.status(run_dir, name)
                    time.sleep(0.05)
                try:
                    after2 = _read_meta(run_dir, name)
                except _CorruptMeta:
                    after2 = None
                if after2 is not None and _meta_generation(after2) == generation:
                    state2 = str(after2.get("state", ""))
                    if state2 in ("idle", "working", "blocked_ui"):
                        return self.status(run_dir, name)
                raise HdError(f"worker {name} failed to start")
            if time.monotonic() >= deadline:
                break
            time.sleep(0.03)
        self._rollback_failed_spawn(run_dir, name, generation)
        raise HdError(f"worker {name} did not become ready")

    def _rollback_failed_spawn(self, run_dir: Path, name: str, generation: int) -> None:
        try:
            with _worker_lock(run_dir, name, self._lock_timeout_s):
                try:
                    meta = _read_meta(run_dir, name)
                except _CorruptMeta:
                    return
                if meta is None or _meta_generation(meta) != generation:
                    return
                holder_pid = _meta_int(meta, "holder_pid")
                pi_pid = _meta_int(meta, "pi_pid")
                holder_start = _meta_str(meta, "holder_starttime")
                holder_cmd = _meta_str(meta, "holder_cmd")
                pi_start = _meta_str(meta, "pi_starttime")
                pi_cmd = _meta_str(meta, "pi_cmd")
                if holder_pid is not None:
                    _terminate_pid(holder_pid, holder_start, holder_cmd, self._stop_timeout_s)
                if pi_pid is not None:
                    _terminate_pid(pi_pid, pi_start, pi_cmd, self._stop_timeout_s)
                session_file = _meta_str(meta, "session_file")
                if session_file:
                    for orphan_pid in _session_orphan_pids(session_file):
                        _terminate_pid(
                            orphan_pid,
                            None,
                            None,
                            self._stop_timeout_s,
                            session_file=session_file,
                        )
                _record_counters_from_meta(run_dir, name, meta)
                _cleanup_if_generation(run_dir, name, generation)
        except HdError:
            return

    def _reap_stale_locked(self, run_dir: Path, name: str, old_meta: Mapping[str, Any]) -> None:
        pi_pid = _meta_int(old_meta, "pi_pid")
        pi_start = _meta_str(old_meta, "pi_starttime")
        pi_cmd = _meta_str(old_meta, "pi_cmd")
        pi_state = _pid_state(pi_pid, pi_start, pi_cmd)
        if pi_state == "unknown":
            raise HdError(f"cannot verify stale pi identity for {name}")
        failed = False
        if (
            pi_pid is not None
            and pi_state == "alive"
            and not _terminate_pid(pi_pid, pi_start, pi_cmd, self._stop_timeout_s)
        ):
            failed = True
        session_file = _meta_str(old_meta, "session_file")
        if session_file:
            for orphan_pid in _session_orphan_pids(session_file):
                if orphan_pid == pi_pid:
                    continue
                if not _terminate_pid(
                    orphan_pid, None, None, self._stop_timeout_s, session_file=session_file
                ):
                    failed = True
        if failed:
            raise HdError(f"cannot confirm stale pi for {name} is dead")

    def prompt(self, run_dir: Path, name: str, text: str) -> int:
        _validate_name(name)
        run = _absolute(run_dir)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta as error:
            raise HdError(f"corrupt metadata for {name}") from error
        if meta is None:
            raise HdError(f"no worker {name}")
        sock_path = _socket_from_meta(meta, run, name)
        response = _request_socket(sock_path, {"op": "prompt", "text": text}, timeout_s=5.0)
        if not response.get("ok"):
            raise HdError(str(response.get("error") or "prompt rejected"))
        turn_id = response.get("turn_id")
        if not isinstance(turn_id, int):
            raise HdError("prompt response missing turn_id")
        return turn_id

    def wait_handle(self, run_dir: Path, name: str, turn_id: int) -> _RpcWaitHandle:
        _validate_name(name)
        run = _absolute(run_dir)
        generation = 0
        try:
            meta = _read_meta(run, name)
            generation = _meta_generation(meta)
        except _CorruptMeta:
            generation = 0
        if generation == 0:
            result = _read_turn_file(run, name)
            if result is not None:
                generation = result.generation
        return _RpcWaitHandle(self, run, name, turn_id, generation)

    def ack_turn(self, run_dir: Path, name: str, turn_id: int) -> None:
        _validate_name(name)
        run = _absolute(run_dir)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta:
            meta = None
        generation = _meta_generation(meta) if meta is not None else 0
        if meta is not None:
            sock_path = _socket_from_meta(meta, run, name)
            with suppress(HdError):
                _request_socket(
                    sock_path,
                    {"op": "ack", "turn_id": turn_id},
                    timeout_s=1.0,
                )
        with _worker_lock(run, name, self._lock_timeout_s):
            result = _read_turn_file(run, name)
            if result is None or result.turn_id != turn_id:
                return
            if generation and result.generation != generation:
                return
            with suppress(FileNotFoundError):
                _turn_path(run, name).unlink()

    def abort(self, run_dir: Path, name: str) -> None:
        _validate_name(name)
        run = _absolute(run_dir)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta as error:
            raise HdError(f"corrupt metadata for {name}") from error
        if meta is None:
            raise HdError(f"no worker {name}")
        sock_path = _socket_from_meta(meta, run, name)
        response = _request_socket(sock_path, {"op": "abort"}, timeout_s=5.0)
        if not response.get("ok"):
            raise HdError(str(response.get("error") or "abort failed"))

    def stop(self, run_dir: Path, name: str) -> None:
        _validate_name(name)
        run = _absolute(run_dir)
        _ensure_private_dir(run)
        try:
            meta = _read_meta(run, name)
        except _CorruptMeta as error:
            raise HdError(f"corrupt metadata for {name}") from error
        if meta is None:
            if _lock_held(run, name):
                raise HdError(f"worker {name} startup is in progress")
            return
        captured = dict(meta)
        generation = _meta_generation(captured)
        holder_pid = _meta_int(captured, "holder_pid")
        holder_start = _meta_str(captured, "holder_starttime")
        holder_cmd = _meta_str(captured, "holder_cmd")
        pi_pid = _meta_int(captured, "pi_pid")
        pi_start = _meta_str(captured, "pi_starttime")
        pi_cmd = _meta_str(meta, "pi_cmd")
        sock_path = _socket_from_meta(captured, run, name)
        meta_stop_timeout = captured.get("stop_timeout_s")
        holder_stop_timeout = self._stop_timeout_s
        if isinstance(meta_stop_timeout, (int, float)):
            holder_stop_timeout = max(holder_stop_timeout, float(meta_stop_timeout))
        shutdown_sent = False
        try:
            response = _request_socket(sock_path, {"op": "shutdown"}, timeout_s=2.0)
            shutdown_sent = bool(response.get("ok"))
        except HdError:
            shutdown_sent = False
        deadline = time.monotonic() + holder_stop_timeout + 3.0
        holder_dead = False
        pi_dead = False

        def refresh_dead_flags() -> tuple[bool, bool]:
            h_state = _pid_state(holder_pid, holder_start, holder_cmd)
            p_state = _pid_state(pi_pid, pi_start, pi_cmd)
            h_dead = holder_pid is None or h_state == "dead"
            p_dead = pi_pid is None or p_state == "dead"
            if holder_pid is not None and generation:
                local_exit = _poll_local_holder(run, name, generation)
                if local_exit is not None:
                    h_dead = True
            return h_dead, p_dead

        while time.monotonic() < deadline:
            holder_dead, pi_dead = refresh_dead_flags()
            if holder_dead and pi_dead:
                try:
                    current_meta = _read_meta(run, name)
                except _CorruptMeta:
                    current_meta = None
                if current_meta is None or _meta_generation(current_meta) != generation:
                    break
                if shutdown_sent:
                    break
            try:
                current_meta2 = _read_meta(run, name)
            except _CorruptMeta:
                current_meta2 = None
            if current_meta2 is None:
                break
            if _meta_generation(current_meta2) != generation:
                break
            time.sleep(0.03)
        holder_dead, pi_dead = refresh_dead_flags()
        if holder_dead and pi_dead:
            if generation:
                _poll_local_holder(run, name, generation)
            with _worker_lock(run, name, self._lock_timeout_s):
                try:
                    current_meta3 = _read_meta(run, name)
                except _CorruptMeta:
                    current_meta3 = None
                if current_meta3 is not None and _meta_generation(current_meta3) == generation:
                    self._clear_worker_quietly(captured, run, name)
                    _record_counters_from_meta(run, name, current_meta3)
                    _cleanup_if_generation(run, name, generation)
            if generation:
                _forget_local_holder(run, name, generation)
            return
        with _worker_lock(run, name, self._lock_timeout_s):
            try:
                current_meta4 = _read_meta(run, name)
            except _CorruptMeta:
                current_meta4 = None
            same_generation = (
                current_meta4 is not None and _meta_generation(current_meta4) == generation
            )
            effective_meta = captured if same_generation else captured
            if pi_pid is not None:
                p_state_now = _pid_state(pi_pid, pi_start, pi_cmd)
                if p_state_now == "unknown":
                    raise HdError(f"cannot verify pi identity for {name}")
                if p_state_now == "alive" and not _terminate_pid(
                    pi_pid, pi_start, pi_cmd, self._stop_timeout_s
                ):
                    raise HdError(f"cannot confirm pi for {name} is dead")
            session_file = _meta_str(effective_meta, "session_file")
            if session_file:
                for orphan_pid in _session_orphan_pids(session_file):
                    if orphan_pid == pi_pid:
                        continue
                    if not _terminate_pid(
                        orphan_pid,
                        None,
                        None,
                        self._stop_timeout_s,
                        session_file=session_file,
                    ):
                        raise HdError(f"cannot confirm stale pi for {name} is dead")
            if holder_pid is not None:
                h_state_now = _pid_state(holder_pid, holder_start, holder_cmd)
                if h_state_now == "unknown":
                    raise HdError(f"cannot verify holder identity for {name}")
                if h_state_now == "alive" and not _terminate_pid(
                    holder_pid, holder_start, holder_cmd, self._stop_timeout_s
                ):
                    raise HdError(f"cannot confirm holder for {name} is dead")
            if generation:
                _poll_local_holder(run, name, generation)
            try:
                current_meta5 = _read_meta(run, name)
            except _CorruptMeta:
                current_meta5 = None
            if current_meta5 is not None and _meta_generation(current_meta5) == generation:
                self._clear_worker_quietly(captured, run, name)
                _record_counters_from_meta(run, name, current_meta5)
                _cleanup_if_generation(run, name, generation)
        if generation:
            _forget_local_holder(run, name, generation)

    def _clear_worker_quietly(self, meta: Mapping[str, Any], run_dir: Path, name: str) -> None:
        try:
            sink_value = meta.get("progress_sink")
            if not isinstance(sink_value, dict):
                return
            spec = ProgressSinkSpec.from_dict(cast(dict[str, Any], sink_value))
            target_value = meta.get("progress_target")
            target: ProgressTarget | None = None
            if isinstance(target_value, dict):
                target = ProgressTarget.from_dict(cast(dict[str, Any], target_value))

            def probe_fn(probe_dir: Path, probe_name: str) -> Liveness:
                return self.probe(probe_dir, probe_name)

            sink = make_progress_sink(spec, probe_fn)
            sink.clear_worker(target, run_dir, name)
        except Exception:
            return


class _Holder:
    def __init__(
        self,
        run_dir: Path,
        name: str,
        generation: int,
        launch_config_path: Path,
    ) -> None:
        self._run_dir = _absolute(run_dir)
        self._name = name
        self._generation = generation
        self._launch_config_path = launch_config_path
        self._meta: dict[str, Any] = {}
        self._meta_lock = threading.RLock()
        self._cond = threading.Condition(threading.RLock())
        self._write_lock = threading.Lock()
        self._log_lock = threading.Lock()
        self._log_fd: int | None = None
        self._pi: subprocess.Popen[bytes] | None = None
        self._pi_pid: int | None = None
        self._server: socket.socket | None = None
        self._server_stop = threading.Event()
        self._ready = False
        self._startup_failed = False
        self._startup_event = threading.Event()
        self._pi_exited = threading.Event()
        self._pi_exit_code: int | None = None
        self._shutting_down = False
        self._shutdown_thread: threading.Thread | None = None
        self._cmd_seq = 0
        self._pending: dict[str, str] = {}
        self._startup_cmd_id = f"startup-{generation}"
        self._sock_path = _socket_path(self._run_dir, self._name)
        self._session_file = ""
        self._progress_target: ProgressTarget | None = None
        self._sink: ProgressSink | None = None
        self._startup_timeout_s = DEFAULT_STARTUP_TIMEOUT_S
        self._stop_timeout_s = DEFAULT_STOP_TIMEOUT_S
        self._lock_timeout_s = DEFAULT_LOCK_TIMEOUT_S
        self._current_turn_id: int | None = None
        self._current_prompt_cmd_id: str | None = None
        self._persisted_result: TurnResult | None = None
        self._blocked_ui: BlockedUi | None = None
        self._tool: str | None = None
        self._ctx = ""
        self._prompt_text = ""
        self._last_text = ""
        self._stream_text = ""
        self._provider_candidate: str | None = None
        self._fatal_extension_error: str | None = None
        self._aborted_candidate = False
        self._stderr_tail = bytearray()
        self._reader_thread: threading.Thread | None = None
        self._stderr_thread: threading.Thread | None = None
        self._launch: WorkerLaunch | None = None

    def _append_log_bytes(self, data: bytes) -> None:
        if not data:
            return
        with self._log_lock:
            if self._log_fd is None:
                try:
                    self._log_fd = os.open(
                        _log_path(self._run_dir, self._name),
                        os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                        0o600,
                    )
                    os.fchmod(self._log_fd, 0o600)
                except OSError:
                    return
            with suppress(OSError):
                os.write(self._log_fd, data)

    def _append_log_text(self, text: str) -> None:
        self._append_log_bytes(text.encode("utf-8", errors="replace"))

    def _write_meta_locked(self) -> None:
        _atomic_write_json(_meta_path(self._run_dir, self._name), dict(self._meta))

    def _update_meta(self, **changes: Any) -> None:
        with self._meta_lock:
            self._meta.update(changes)
            self._write_meta_locked()

    def _status_snapshot(
        self,
        state: WorkerState | None = None,
        tool: str | None = None,
        _use_tool_arg: bool = False,
    ) -> WorkerStatus:
        with self._meta_lock:
            meta = dict(self._meta)
        raw_state = str(meta.get("state", "unknown"))
        allowed = ("starting", "idle", "working", "blocked_ui", "dead", "unknown")
        meta_state = cast(WorkerState, raw_state if raw_state in allowed else "unknown")
        blocked = _blocked_from_dict(meta.get("blocked_ui"))
        tool_value = meta.get("tool")
        current_tool: str | None = None if tool_value is None else str(tool_value)
        if _use_tool_arg:
            current_tool = tool
        return WorkerStatus(
            name=self._name,
            liveness="alive",
            state=state if state is not None else meta_state,
            tool=current_tool,
            ctx=str(meta.get("ctx") or ""),
            session_file=_meta_str(meta, "session_file"),
            generation=self._generation,
            blocked_ui=blocked,
        )

    def _local_probe(self, run_dir: Path, name: str) -> Liveness:
        if _absolute(run_dir) != self._run_dir or name != self._name:
            return "dead"
        if self._pi is not None and self._pi.poll() is None:
            return "alive"
        if self._ready and not self._pi_exited.is_set():
            return "alive"
        return "dead"

    def _refresh_sink(self, status: WorkerStatus) -> None:
        if self._sink is None:
            return
        try:
            self._sink.refresh(self._progress_target, self._run_dir, self._name, status)
        except Exception:
            self._append_log_text("progress refresh failed\n")

    def _clear_sink(self) -> None:
        if self._sink is None:
            return
        try:
            self._sink.clear_worker(self._progress_target, self._run_dir, self._name)
        except Exception:
            self._append_log_text("progress clear failed\n")

    def _send_pi(self, payload: Mapping[str, Any]) -> None:
        process = self._pi
        if process is None or process.stdin is None:
            raise HdError("pi is not running")
        line = json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") + b"\n"
        with self._write_lock:
            process.stdin.write(line)
            process.stdin.flush()

    def _load_config(self) -> WorkerLaunch:
        try:
            config = _read_json_file(self._launch_config_path)
        except FileNotFoundError as error:
            raise HdError("launch config missing") from error
        except _CorruptMeta as error:
            raise HdError("launch config corrupt") from error
        launch_data = config.get("launch")
        if not isinstance(launch_data, dict):
            raise HdError("launch config missing launch data")
        raw_launch = cast(dict[str, Any], launch_data)
        generation_value = config.get("generation")
        if isinstance(generation_value, int) and generation_value != self._generation:
            raise HdError("launch config generation mismatch")
        sock_value = config.get("sock_path")
        if isinstance(sock_value, str) and sock_value:
            self._sock_path = Path(sock_value)
        session_value = config.get("session_file")
        if isinstance(session_value, str):
            self._session_file = session_value
        startup_value = config.get("startup_timeout_s")
        if isinstance(startup_value, (int, float)):
            self._startup_timeout_s = float(startup_value)
        stop_value = config.get("stop_timeout_s")
        if isinstance(stop_value, (int, float)):
            self._stop_timeout_s = float(stop_value)
        target_data = raw_launch.get("progress_target")
        target: ProgressTarget | None = None
        if isinstance(target_data, dict):
            target = ProgressTarget.from_dict(cast(dict[str, Any], target_data))
        self._progress_target = target
        sink_data = raw_launch.get("progress_sink")
        if not isinstance(sink_data, dict):
            raise HdError("launch config missing progress sink")
        spec = ProgressSinkSpec.from_dict(cast(dict[str, Any], sink_data))
        try:
            self._sink = make_progress_sink(spec, self._local_probe)
        except Exception as error:
            raise HdError(f"cannot create progress sink: {error}") from error
        resume_value = raw_launch.get("resume_session")
        thinking_value = raw_launch.get("thinking")
        extra_raw = raw_launch.get("extra_env")
        extra_env: tuple[tuple[str, str], ...] = ()
        if isinstance(extra_raw, list):
            pairs: list[tuple[str, str]] = []
            for item in extra_raw:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    pairs.append((str(item[0]), str(item[1])))
            extra_env = tuple(pairs)
        tools_raw = raw_launch.get("tools")
        system_raw = raw_launch.get("system_prompts")
        extensions_raw = raw_launch.get("extensions")
        launch = WorkerLaunch(
            run_dir=Path(str(raw_launch.get("run_dir", str(self._run_dir)))),
            name=str(raw_launch.get("name", self._name)),
            cwd=Path(str(raw_launch.get("cwd", str(self._run_dir)))),
            model=str(raw_launch.get("model", "")),
            thinking=None if thinking_value is None else str(thinking_value),
            tools=tuple(str(item) for item in tools_raw) if isinstance(tools_raw, list) else (),
            system_prompts=(
                tuple(Path(str(item)) for item in system_raw)
                if isinstance(system_raw, list)
                else ()
            ),
            extensions=(
                tuple(Path(str(item)) for item in extensions_raw)
                if isinstance(extensions_raw, list)
                else ()
            ),
            session_dir=Path(str(raw_launch.get("session_dir", str(self._run_dir)))),
            resume_session=Path(str(resume_value)) if isinstance(resume_value, str) else None,
            extra_env=extra_env,
            progress_target=target,
            progress_sink=spec,
        )
        if not self._session_file and launch.resume_session is not None:
            self._session_file = str(launch.resume_session)
        return launch

    def _build_pi_argv_and_env(self, launch: WorkerLaunch) -> tuple[list[str], dict[str, str]]:
        argv: list[str] = ["pi", "--mode", "rpc"]
        if launch.extensions:
            argv.append("--no-extensions")
            for extension in launch.extensions:
                argv.extend(["-e", str(extension)])
        argv.extend(["--session", self._session_file])
        argv.extend(["--model", launch.model])
        if launch.thinking:
            argv.extend(["--thinking", launch.thinking])
        if launch.tools:
            argv.extend(["--tools", ",".join(launch.tools)])
        for prompt_path in launch.system_prompts:
            argv.extend(["--append-system-prompt", str(prompt_path)])
        env = dict(os.environ)
        for key, value in launch.extra_env:
            env[key] = value
        for key in STRIP_ENV_VARS:
            env.pop(key, None)
        env["PI_PROGRAM_STATUS"] = "0"
        return argv, env

    def _bind_socket(self) -> None:
        parent = self._sock_path.parent
        _ensure_private_dir(parent)
        if parent != self._run_dir:
            _ensure_private_dir(parent.parent)
            _ensure_private_dir(parent)
        with suppress(FileNotFoundError):
            self._sock_path.unlink()
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(self._sock_path))
        with suppress(OSError):
            os.chmod(self._sock_path, 0o600)
        server.listen(32)
        server.settimeout(0.2)
        self._server = server

    def _serve_accept(self) -> None:
        server = self._server
        if server is None:
            return
        while not self._server_stop.is_set():
            try:
                connection, _address = server.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            thread = threading.Thread(target=self._handle_client, args=(connection,), daemon=True)
            thread.start()

    def _handle_client(self, connection: socket.socket) -> None:
        try:
            connection.settimeout(30.0)
            stream = connection.makefile("rb")
            try:
                line = stream.readline()
            finally:
                pass
            if not line:
                return
            if line.endswith(b"\n"):
                line = line[:-1]
            if line.endswith(b"\r"):
                line = line[:-1]
            try:
                request = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._send_client(connection, {"ok": False, "error": "invalid request"})
                return
            if not isinstance(request, dict):
                self._send_client(connection, {"ok": False, "error": "invalid request"})
                return
            response = self._handle_request(cast(dict[str, Any], request))
            self._send_client(connection, response)
        except (OSError, HdError):
            return
        finally:
            with suppress(OSError):
                connection.close()

    def _send_client(self, connection: socket.socket, payload: Mapping[str, Any]) -> None:
        with suppress(OSError):
            connection.sendall(
                json.dumps(dict(payload), ensure_ascii=False).encode("utf-8") + b"\n"
            )

    def _handle_request(self, request: dict[str, Any]) -> dict[str, Any]:
        op = str(request.get("op", ""))
        if op == "ping" or op == "status":
            with self._cond:
                snapshot = self._status_snapshot()
                return {
                    "ok": True,
                    "generation": self._generation,
                    "state": snapshot.state,
                    "tool": snapshot.tool,
                    "ctx": snapshot.ctx,
                    "blocked_ui": _blocked_to_dict(snapshot.blocked_ui),
                    "current_turn_id": self._current_turn_id,
                    "status": {
                        "name": snapshot.name,
                        "liveness": snapshot.liveness,
                        "state": snapshot.state,
                        "tool": snapshot.tool,
                        "ctx": snapshot.ctx,
                        "session_file": snapshot.session_file,
                        "generation": snapshot.generation,
                        "blocked_ui": _blocked_to_dict(snapshot.blocked_ui),
                    },
                }
        if op == "prompt":
            text_value = request.get("text")
            return self._op_prompt(text_value if isinstance(text_value, str) else "")
        if op == "wait":
            turn_value = request.get("turn_id")
            timeout_value = request.get("timeout_s")
            turn_id = turn_value if isinstance(turn_value, int) else 0
            wait_timeout = float(timeout_value) if isinstance(timeout_value, (int, float)) else 0.4
            return self._op_wait(turn_id, wait_timeout)
        if op == "ack":
            turn_value2 = request.get("turn_id")
            ack_id = turn_value2 if isinstance(turn_value2, int) else 0
            with self._cond:
                if self._persisted_result is not None and self._persisted_result.turn_id == ack_id:
                    self._persisted_result = None
            return {"ok": True}
        if op == "abort":
            return self._op_abort()
        if op == "shutdown":
            return self._op_shutdown()
        return {"ok": False, "error": f"unknown op {op}"}

    def _op_prompt(self, text: str) -> dict[str, Any]:
        with self._cond:
            if not self._ready:
                return {"ok": False, "error": "worker is starting"}
            if self._shutting_down:
                return {"ok": False, "error": "worker is stopping"}
            if self._pi is None or self._pi.poll() is not None:
                return {"ok": False, "error": "worker pi is not running"}
            if self._current_turn_id is not None:
                return {"ok": False, "error": "turn already in flight"}
            with self._meta_lock:
                next_value = self._meta.get("next_turn_id")
                turn_id = next_value if isinstance(next_value, int) and next_value > 0 else 1
                self._meta["next_turn_id"] = turn_id + 1
                self._meta["current_turn_id"] = turn_id
                self._meta["state"] = "working"
                self._meta["prompt_text"] = text
                self._meta["text"] = ""
                self._meta["tool"] = None
                self._ctx = text.strip().splitlines()[0][:120] if text.strip() else ""
                self._meta["ctx"] = self._ctx
                self._meta["blocked_ui"] = None
                self._write_meta_locked()
            self._current_turn_id = turn_id
            self._prompt_text = text
            self._last_text = ""
            self._stream_text = ""
            self._provider_candidate = None
            self._fatal_extension_error = None
            self._aborted_candidate = False
            self._blocked_ui = None
            self._tool = None
            self._cmd_seq += 1
            cmd_id = f"cmd-{self._cmd_seq}"
            self._current_prompt_cmd_id = cmd_id
            self._pending[cmd_id] = "prompt"
            snapshot = self._status_snapshot(state="working", tool=None, _use_tool_arg=True)
        try:
            self._send_pi({"type": "prompt", "id": cmd_id, "message": text})
        except (OSError, HdError) as error:
            with self._cond:
                if self._current_turn_id == turn_id:
                    self._current_turn_id = None
                    self._current_prompt_cmd_id = None
                    self._pending.pop(cmd_id, None)
            self._update_meta(state="idle", current_turn_id=None, blocked_ui=None)
            return {"ok": False, "error": str(error)}
        self._refresh_sink(snapshot)
        return {"ok": True, "turn_id": turn_id}

    def _op_wait(self, turn_id: int, timeout_s: float) -> dict[str, Any]:
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._cond:
            while True:
                if (
                    self._persisted_result is not None
                    and self._persisted_result.turn_id == turn_id
                    and self._persisted_result.status != "blocked_ui"
                ):
                    return {
                        "ok": True,
                        "kind": "terminal",
                        "result": _turn_to_dict(self._persisted_result),
                    }
                if self._current_turn_id == turn_id:
                    if self._blocked_ui is not None:
                        blocked_result = TurnResult(
                            turn_id=turn_id,
                            generation=self._generation,
                            status="blocked_ui",
                            text=self._last_text or self._stream_text,
                            error=None,
                            ctx=self._ctx,
                            blocked_ui=self._blocked_ui,
                            session_file=self._session_file or None,
                        )
                        return {
                            "ok": True,
                            "kind": "blocked",
                            "result": _turn_to_dict(blocked_result),
                        }
                elif (
                    self._persisted_result is not None and self._persisted_result.turn_id == turn_id
                ):
                    return {
                        "ok": True,
                        "kind": "terminal",
                        "result": _turn_to_dict(self._persisted_result),
                    }
                elif self._current_turn_id is not None:
                    return {"ok": True, "kind": "unknown", "result": None}
                else:
                    with self._meta_lock:
                        next_value = self._meta.get("next_turn_id")
                    next_turn = next_value if isinstance(next_value, int) else 1
                    if turn_id < next_turn and self._persisted_result is None:
                        return {"ok": True, "kind": "unknown", "result": None}
                    if turn_id >= next_turn:
                        return {"ok": True, "kind": "unknown", "result": None}
                    return {"ok": True, "kind": "unknown", "result": None}
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": True, "kind": "timeout", "result": None}
                self._cond.wait(timeout=min(remaining, 0.5))

    def _cancel_blocked_ui_locked(self) -> dict[str, Any] | None:
        if self._blocked_ui is None:
            return None
        return {
            "type": "extension_ui_response",
            "id": self._blocked_ui.id,
            "cancelled": True,
        }

    def _op_abort(self) -> dict[str, Any]:
        cancel_payload: dict[str, Any] | None = None
        with self._cond:
            if self._current_turn_id is None:
                return {"ok": True}
            cancel_payload = self._cancel_blocked_ui_locked()
            self._aborted_candidate = True
            self._cmd_seq += 1
            cmd_id = f"cmd-{self._cmd_seq}"
            self._pending[cmd_id] = "abort"
        try:
            if cancel_payload is not None:
                self._send_pi(cancel_payload)
            self._send_pi({"type": "abort", "id": cmd_id})
        except (OSError, HdError):
            pass
        return {"ok": True}

    def _op_shutdown(self) -> dict[str, Any]:
        with self._cond:
            if self._shutdown_thread is not None and self._shutdown_thread.is_alive():
                return {"ok": True}
            self._shutting_down = True
            thread = threading.Thread(target=self._shutdown_worker, daemon=True)
            self._shutdown_thread = thread
            thread.start()
        return {"ok": True}

    def _shutdown_worker(self) -> None:
        with self._cond:
            cancel_payload = self._cancel_blocked_ui_locked()
        if cancel_payload is not None:
            with suppress(OSError, HdError):
                self._send_pi(cancel_payload)
        self._terminate_pi()

    def _terminate_pi(self) -> bool:
        process = self._pi
        if process is None:
            return True
        if process.poll() is not None:
            return True
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
        if self._wait_pi_dead(self._stop_timeout_s):
            return True
        with suppress(ProcessLookupError, OSError):
            process.send_signal(signal.SIGTERM)
        if self._wait_pi_dead(self._stop_timeout_s):
            return True
        with suppress(ProcessLookupError, OSError):
            process.send_signal(signal.SIGKILL)
        if self._wait_pi_dead(self._stop_timeout_s):
            return True
        return process.poll() is not None

    def _wait_pi_dead(self, timeout_s: float) -> bool:
        process = self._pi
        if process is None:
            return True
        deadline = time.monotonic() + max(0.0, timeout_s)
        while time.monotonic() < deadline:
            if process.poll() is not None:
                return True
            time.sleep(0.02)
        return process.poll() is not None

    def _stderr_loop(self) -> None:
        process = self._pi
        if process is None or process.stderr is None:
            return
        fd = process.stderr.fileno()
        while True:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                return
            if not chunk:
                return
            with self._cond:
                self._stderr_tail += chunk
                if len(self._stderr_tail) > 16384:
                    del self._stderr_tail[: len(self._stderr_tail) - 16384]
            self._append_log_bytes(chunk)

    def _reader_loop(self) -> None:
        process = self._pi
        if process is None or process.stdout is None:
            self._pi_exited.set()
            self._startup_event.set()
            return
        fd = process.stdout.fileno()
        buffer = bytearray()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if not chunk:
                if buffer:
                    line = bytes(buffer)
                    buffer.clear()
                    if line.endswith(b"\r"):
                        line = line[:-1]
                    if line.strip():
                        self._append_log_bytes(line + b"\n")
                        self._dispatch_line(line)
                break
            buffer += chunk
            while b"\n" in buffer:
                newline = buffer.find(b"\n")
                line = bytes(buffer[:newline])
                del buffer[: newline + 1]
                if line.endswith(b"\r"):
                    line = line[:-1]
                if not line.strip():
                    continue
                self._append_log_bytes(line + b"\n")
                self._dispatch_line(line)
        exit_code = process.poll()
        if exit_code is None:
            try:
                exit_code = process.wait(timeout=2)
            except (subprocess.SubprocessError, OSError):
                exit_code = process.poll()
        self._pi_exit_code = exit_code
        if not self._ready:
            self._startup_failed = True
        self._startup_event.set()
        self._pi_exited.set()

    def _dispatch_line(self, line: bytes) -> None:
        try:
            parsed = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(parsed, dict):
            return
        self._on_pi_event(cast(dict[str, Any], parsed))

    def _on_pi_event(self, payload: dict[str, Any]) -> None:
        event_type = str(payload.get("type", ""))
        if event_type == "response":
            self._on_pi_response(payload)
            return
        sink_status: WorkerStatus | None = None
        sink_clear = False
        with self._cond:
            if self._current_turn_id is None:
                return
            if event_type == "extension_ui_request":
                method = str(payload.get("method", ""))
                if method not in DIALOG_METHODS:
                    return
                timeout_value = payload.get(
                    "timeout_ms", payload.get("timeoutMs", payload.get("timeout"))
                )
                timeout_ms: int | None = None
                if isinstance(timeout_value, int):
                    timeout_ms = timeout_value
                elif isinstance(timeout_value, float):
                    timeout_ms = int(timeout_value)
                blocked = BlockedUi(
                    id=str(payload.get("id", payload.get("requestId", ""))),
                    method=method,
                    title=str(payload.get("title", payload.get("label", ""))),
                    timeout_ms=timeout_ms,
                )
                self._blocked_ui = blocked
                with self._meta_lock:
                    self._meta["state"] = "blocked_ui"
                    self._meta["blocked_ui"] = _blocked_to_dict(blocked)
                    self._write_meta_locked()
                sink_status = self._status_snapshot(state="blocked_ui")
                self._cond.notify_all()
            elif event_type in ("tool_execution_start", "tool_start", "toolExecutionStart"):
                tool_name = self._tool_name_from(payload)
                self._blocked_ui = None
                if tool_name:
                    self._tool = tool_name
                    args_value = payload.get("args")
                    args_text = _error_text(args_value) if args_value is not None else ""
                    self._ctx = f"{tool_name}: {args_text[:80]}" if args_text else tool_name
                    with self._meta_lock:
                        self._meta["state"] = "working"
                        self._meta["tool"] = tool_name
                        self._meta["last_tool"] = tool_name
                        self._meta["ctx"] = self._ctx
                        self._meta["blocked_ui"] = None
                        self._write_meta_locked()
                    sink_status = self._status_snapshot(state="working")
                self._cond.notify_all()
            elif event_type in ("tool_execution_end", "tool_end", "toolExecutionEnd"):
                tool_name = self._tool_name_from(payload)
                if not tool_name or self._tool == tool_name:
                    self._tool = None
                    self._ctx = (
                        self._prompt_text.strip().splitlines()[0][:120]
                        if self._prompt_text.strip()
                        else ""
                    )
                    with self._meta_lock:
                        self._meta["tool"] = None
                        self._meta["ctx"] = self._ctx
                        self._write_meta_locked()
                    sink_status = self._status_snapshot(state="working")
                self._cond.notify_all()
            elif event_type == "message_start":
                message_value = payload.get("message")
                if isinstance(message_value, dict):
                    role_value = message_value.get("role")
                    if role_value in (None, "assistant"):
                        self._stream_text = ""
                self._blocked_ui = None
                with self._meta_lock:
                    if self._meta.get("blocked_ui") is not None:
                        self._meta["blocked_ui"] = None
                        if str(self._meta.get("state")) == "blocked_ui":
                            self._meta["state"] = "working"
                        self._write_meta_locked()
                self._cond.notify_all()
            elif event_type == "message_update":
                assistant_event = payload.get("assistantMessageEvent")
                delta_text = ""
                if (
                    isinstance(assistant_event, dict)
                    and assistant_event.get("type") == "text_delta"
                ):
                    delta_value = assistant_event.get("delta")
                    if isinstance(delta_value, str):
                        delta_text = delta_value
                    elif isinstance(delta_value, (int, float)):
                        delta_text = str(delta_value)
                if not delta_text:
                    delta_value2 = payload.get("delta")
                    if isinstance(delta_value2, str):
                        delta_text = delta_value2
                if delta_text:
                    self._stream_text += delta_text
                self._cond.notify_all()
            elif event_type == "message_end":
                message_value2 = payload.get("message")
                text = _extract_message_text(message_value2)
                if text:
                    self._last_text = text
                    self._stream_text = text
                    with self._meta_lock:
                        self._meta["text"] = text
                if isinstance(message_value2, dict):
                    stop_reason = str(message_value2.get("stopReason", ""))
                    if stop_reason == "error":
                        error_message = message_value2.get("errorMessage")
                        self._provider_candidate = (
                            str(error_message) if error_message else "provider error"
                        )
                    elif stop_reason:
                        self._provider_candidate = None
                self._blocked_ui = None
                with self._meta_lock:
                    self._meta["blocked_ui"] = None
                    if str(self._meta.get("state")) == "blocked_ui":
                        self._meta["state"] = "working"
                    self._write_meta_locked()
                self._cond.notify_all()
            elif event_type == "turn_end":
                turn_message = payload.get("message")
                if isinstance(turn_message, dict):
                    text2 = _extract_message_text(turn_message)
                    if text2:
                        self._last_text = text2
                        with self._meta_lock:
                            self._meta["text"] = text2
                            self._write_meta_locked()
                elif isinstance(turn_message, str) and turn_message:
                    self._last_text = turn_message
                self._cond.notify_all()
            elif event_type == "agent_end":
                self._cond.notify_all()
                return
            elif event_type == "auto_retry_end":
                success_value = payload.get("success")
                if success_value is True:
                    self._provider_candidate = None
                elif success_value is False:
                    final_error = payload.get("finalError", payload.get("error"))
                    self._provider_candidate = _error_text(final_error) or "provider error"
                self._cond.notify_all()
            elif event_type == "compaction_end":
                compaction_error = payload.get("errorMessage", payload.get("error"))
                if compaction_error:
                    self._provider_candidate = _error_text(compaction_error)
                self._cond.notify_all()
            elif event_type == "extension_error":
                error_value2 = payload.get("error", payload.get("message"))
                error_text = _error_text(error_value2)
                if (
                    payload.get("fatal") is True
                    or payload.get("isFatal") is True
                    or str(payload.get("severity", "")) == "fatal"
                ):
                    self._fatal_extension_error = error_text or "extension error"
                self._cond.notify_all()
            elif event_type == "aborted":
                self._aborted_candidate = True
                self._cond.notify_all()
            elif event_type == "agent_settled":
                status_value, error_value3 = self._settled_status(payload)
                text3 = self._last_text or self._stream_text
                self._finish_turn_locked(status_value, text3, error_value3)
                sink_status = self._status_snapshot(state="idle")
            else:
                self._cond.notify_all()
                return
        if sink_status is not None:
            self._refresh_sink(sink_status)
        if sink_clear:
            self._clear_sink()

    def _tool_name_from(self, payload: Mapping[str, Any]) -> str:
        for key in ("toolName", "tool_name", "name", "tool"):
            value = payload.get(key)
            if isinstance(value, str) and value:
                return value
        return ""

    def _settled_status(self, payload: Mapping[str, Any]) -> tuple[str, str | None]:
        if self._fatal_extension_error is not None:
            return ("local_error", self._fatal_extension_error)
        if self._provider_candidate is not None:
            return ("provider_error", self._provider_candidate)
        if self._aborted_candidate or payload.get("aborted") is True:
            return ("cancelled", "aborted")
        return ("done", None)

    def _finish_turn_locked(self, status: str, text: str, error: str | None) -> TurnResult | None:
        turn_id = self._current_turn_id
        if turn_id is None:
            return None
        result = TurnResult(
            turn_id=turn_id,
            generation=self._generation,
            status=cast(Any, status),
            text=text,
            error=error,
            ctx=self._ctx,
            blocked_ui=self._blocked_ui if status == "blocked_ui" else None,
            session_file=self._session_file or None,
        )
        _atomic_write_json(_turn_path(self._run_dir, self._name), _turn_to_dict(result))
        self._persisted_result = result
        self._current_turn_id = None
        self._current_prompt_cmd_id = None
        self._blocked_ui = None
        self._tool = None
        with self._meta_lock:
            self._meta["state"] = "idle"
            self._meta["current_turn_id"] = None
            self._meta["tool"] = None
            self._meta["blocked_ui"] = None
            self._meta["text"] = text
            self._write_meta_locked()
        self._cond.notify_all()
        return result

    def _finish_turn(self, status: str, text: str, error: str | None) -> TurnResult | None:
        result: TurnResult | None = None
        with self._cond:
            result = self._finish_turn_locked(status, text, error)
            snapshot = self._status_snapshot(state="idle")
        if result is not None:
            self._refresh_sink(snapshot)
            if status in ("worker_exited", "cancelled"):
                self._clear_sink()
        return result

    def _on_pi_response(self, payload: dict[str, Any]) -> None:
        command_id = payload.get("id")
        if not isinstance(command_id, str):
            return
        command = self._pending.pop(command_id, "")
        if command == "get_state" or command_id == self._startup_cmd_id:
            if payload.get("success") is False:
                self._startup_failed = True
            self._startup_event.set()
            return
        if command != "prompt":
            return
        success_value = payload.get("success")
        with self._cond:
            if self._current_turn_id is None or self._current_prompt_cmd_id != command_id:
                return
            if success_value is False:
                error_text = _error_text(payload.get("error")) or "prompt rejected"
                result = self._finish_turn_locked(
                    "local_error", self._last_text or self._stream_text, error_text
                )
                snapshot = self._status_snapshot(state="idle")
                if result is not None:
                    self._refresh_sink(snapshot)
                return
            data_value = payload.get("data")
            if isinstance(data_value, dict) and data_value.get("disposition") == "handled":
                result2 = self._finish_turn_locked(
                    "done", self._last_text or self._stream_text, None
                )
                snapshot2 = self._status_snapshot(state="idle")
                if result2 is not None:
                    self._refresh_sink(snapshot2)
                return

    def run(self) -> int:
        launch: WorkerLaunch
        try:
            launch = self._load_config()
        except Exception as error:
            self._startup_failed = True
            self._append_log_text(f"holder config failed: {error}\n")
            return 2
        self._launch = launch
        try:
            meta_on_disk = _read_meta(self._run_dir, self._name)
        except _CorruptMeta:
            meta_on_disk = None
        if meta_on_disk is None:
            self._append_log_text("holder meta missing\n")
            return 2
        if _meta_generation(meta_on_disk) != self._generation:
            return 2
        holder_pid_value = _meta_int(meta_on_disk, "holder_pid")
        if holder_pid_value is not None and holder_pid_value != os.getpid():
            return 2
        _ensure_private_dir(self._run_dir)
        argv, env = self._build_pi_argv_and_env(launch)
        server_thread: threading.Thread | None = None
        try:
            with _worker_lock(self._run_dir, self._name, max(self._lock_timeout_s, 10.0)):
                with self._meta_lock:
                    self._meta = dict(meta_on_disk)
                    if not self._session_file:
                        self._session_file = str(self._meta.get("session_file") or "")
                    sock_value = self._meta.get("sock_path")
                    if isinstance(sock_value, str) and sock_value:
                        self._sock_path = Path(sock_value)
                    stop_value = self._meta.get("stop_timeout_s")
                    if isinstance(stop_value, (int, float)):
                        self._stop_timeout_s = float(stop_value)
                    startup_value = self._meta.get("startup_timeout_s")
                    if isinstance(startup_value, (int, float)):
                        self._startup_timeout_s = float(startup_value)
                self._bind_socket()
                server_thread = threading.Thread(target=self._serve_accept, daemon=True)
                server_thread.start()
                try:
                    process = subprocess.Popen(
                        argv,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        cwd=str(launch.cwd),
                        env=env,
                    )
                except OSError as error:
                    self._append_log_text(f"pi launch failed: {error}\n")
                    self._startup_failed = True
                    self._startup_event.set()
                    raise
                self._pi = process
                self._pi_pid = process.pid
                _, pi_start, pi_cmd = _identity_of(process.pid)
                try:
                    pi_pgid = os.getpgid(process.pid)
                except OSError:
                    pi_pgid = process.pid
                with self._meta_lock:
                    self._meta["pi_pid"] = process.pid
                    self._meta["pi_starttime"] = pi_start or None
                    self._meta["pi_cmd"] = pi_cmd or None
                    self._meta["pi_pgid"] = pi_pgid
                    self._meta["state"] = "starting"
                    self._write_meta_locked()
                self._stderr_thread = threading.Thread(target=self._stderr_loop, daemon=True)
                self._stderr_thread.start()
                self._reader_thread = threading.Thread(target=self._reader_loop, daemon=True)
                self._reader_thread.start()
        except HdError:
            self._cleanup_after_failure(server_thread)
            return 1
        except OSError:
            self._cleanup_after_failure(server_thread)
            return 1
        with suppress(OSError):
            self._launch_config_path.unlink()
        self._refresh_sink(self._status_snapshot(state="starting"))
        with self._cond:
            self._pending[self._startup_cmd_id] = "get_state"
        try:
            self._send_pi({"type": "get_state", "id": self._startup_cmd_id})
        except (OSError, HdError):
            self._startup_failed = True
            self._startup_event.set()
        ready = self._startup_event.wait(timeout=max(0.0, self._startup_timeout_s))
        if not ready or self._startup_failed:
            self._terminate_pi()
            if self._reader_thread is not None:
                self._reader_thread.join(timeout=2.0)
            if self._stderr_thread is not None:
                self._stderr_thread.join(timeout=1.0)
            self._cleanup_after_failure(server_thread)
            return 1
        self._ready = True
        self._update_meta(state="idle")
        self._refresh_sink(self._status_snapshot(state="idle"))
        while True:
            if self._pi_exited.wait(timeout=0.1):
                break
            if self._pi is not None and self._pi.poll() is not None:
                self._pi_exited.wait(timeout=0.5)
                break
        if self._reader_thread is not None:
            self._reader_thread.join(timeout=2.0)
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1.0)
        with self._cond:
            current_turn = self._current_turn_id is not None
            shutting_down = self._shutting_down
            last_text = self._last_text or self._stream_text
        if current_turn:
            if shutting_down:
                result = self._finish_turn("cancelled", last_text, "stopped")
            else:
                stderr_tail = bytes(self._stderr_tail).decode("utf-8", errors="replace").strip()
                if not stderr_tail:
                    exit_code = self._pi_exit_code
                    if exit_code is None and self._pi is not None:
                        exit_code = self._pi.poll()
                    stderr_tail = f"pi exited with code {exit_code}"
                result = self._finish_turn("worker_exited", last_text, stderr_tail)
            _ = result
        elif not shutting_down:
            self._clear_sink()
        if shutting_down:
            self._clear_sink()
        self._close_server(server_thread)
        self._cleanup_and_record()
        self._close_log()
        return 0 if shutting_down else 1

    def _cleanup_and_record(self) -> None:
        with self._meta_lock:
            meta_snapshot = dict(self._meta)
        if meta_snapshot:
            _record_counters_from_meta(self._run_dir, self._name, meta_snapshot)
        _cleanup_if_generation(self._run_dir, self._name, self._generation)

    def _cleanup_after_failure(self, server_thread: threading.Thread | None) -> None:
        self._close_server(server_thread)
        self._cleanup_and_record()
        self._close_log()

    def _close_server(self, server_thread: threading.Thread | None) -> None:
        self._server_stop.set()
        server = self._server
        if server is not None:
            with suppress(OSError):
                server.close()
            self._server = None
        if server_thread is not None:
            server_thread.join(timeout=1.0)

    def _close_log(self) -> None:
        with self._log_lock:
            if self._log_fd is not None:
                with suppress(OSError):
                    os.close(self._log_fd)
                self._log_fd = None


def _holder_main(argv: list[str]) -> int:
    if len(argv) < 4:
        return 2
    try:
        run_dir = Path(argv[0])
        name = argv[1]
        generation = int(argv[2])
        launch_config = Path(argv[3])
    except (ValueError, IndexError):
        return 2
    holder = _Holder(run_dir, name, generation, launch_config)
    try:
        return holder.run()
    except Exception:
        with suppress(Exception):
            holder._append_log_text(traceback.format_exc())
        with suppress(Exception):
            meta_data = _read_meta(run_dir, name)
            if meta_data is not None:
                _record_counters_from_meta(run_dir, name, meta_data)
            _cleanup_if_generation(run_dir, name, generation)
        return 1
    finally:
        holder._close_log()


def main() -> None:
    raise SystemExit(_holder_main(sys.argv[1:]))


if __name__ == "__main__":
    main()
