from __future__ import annotations

import concurrent.futures
import signal
import sys
import threading
import time
from collections.abc import Iterable, Sequence
from types import FrameType
from typing import Any, NoReturn

from . import state, verify
from .ask import (
    DEFAULT_TIMEOUT_MS,
    finish,
    notify_wait_phase,
    publish_notify_progress,
    still_working,
)
from .errors import HdError
from .herdr import AgentWaitHandle, HerdrClient
from .zcode_iface import ZCodeAdapter

CANCEL_GRACE_S = 0.2
POLL_INTERVAL_S = 0.05
# ponytail: 50 ms slices starve any real `herdr agent get` slower than the slice, so a 50-400 ms
# probe never reports `blocked` and `hd wait` burns the whole deadline; 400 ms lets a typical
# slow probe report blocked while a signal still cleans up under 1 s. Remaining ceiling: a
# probe slower than 400 ms still starves. Upgrade path: make the probe a cancellable process
# handle instead of slicing.
ZCODE_SLICE_MS = 400
SIGNAL_CODES: dict[int, int] = {
    signal.SIGTERM: 143,
    signal.SIGINT: 130,
    signal.SIGHUP: 129,
}


def _usage() -> NoReturn:
    from .cli import usage

    usage()


class _Handles:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, list[AgentWaitHandle]] = {}

    def add(self, name: str, handle: AgentWaitHandle) -> None:
        with self._lock:
            self._items.setdefault(name, []).append(handle)

    def remove(self, name: str, handle: AgentWaitHandle) -> None:
        with self._lock:
            handles = self._items.get(name, [])
            if handle in handles:
                handles.remove(handle)
            if not handles:
                self._items.pop(name, None)

    def snapshot(self) -> list[AgentWaitHandle]:
        with self._lock:
            return [handle for handles in self._items.values() for handle in handles]

    def terminate_for(self, names: Iterable[str]) -> None:
        with self._lock:
            handles = [handle for name in names for handle in self._items.get(name, [])]
        for handle in handles:
            handle.terminate()

    def any_alive(self) -> bool:
        return any(handle.poll() is None for handle in self.snapshot())

    def terminate_all(self) -> None:
        for handle in self.snapshot():
            handle.terminate()

    def kill_all(self) -> None:
        for handle in self.snapshot():
            handle.kill()


def _wait_zcode(
    name: str,
    timeout: int,
    zcode: ZCodeAdapter,
    cancelled: threading.Event,
) -> str:
    deadline = time.monotonic() + timeout / 1000.0
    while True:
        if cancelled.is_set():
            return "timeout"
        remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
        result = zcode.wait_turn(name, min(ZCODE_SLICE_MS, remaining_ms))
        if result != "timeout":
            return "ready"
        if cancelled.is_set() or time.monotonic() >= deadline:
            return "timeout"


def _wait_state(
    name: str,
    timeout: int,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    handles: _Handles,
    cancelled: threading.Event,
) -> str:
    if state.read_kind(name) == "zcode":
        if not zcode.has_pending_request(name):
            return f"err:no pending request for {name}"
        return _wait_zcode(name, timeout, zcode, cancelled)
    handle = client.agent_wait_handle(state.agent_target(name), timeout_ms=timeout)
    handles.add(name, handle)
    try:
        if cancelled.is_set():
            handle.cancel(grace_s=0)
            return "timeout"
        code = handle.wait()
        return "ready" if code == 0 else "timeout"
    finally:
        handles.remove(name, handle)


def _future_result(future: concurrent.futures.Future[str]) -> str:
    try:
        return future.result()
    except Exception as error:
        return f"err:{error}"


def _wait_phase(
    names: Sequence[str],
    timeout: int,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    handles: _Handles,
    cancelled: threading.Event,
    stop: dict[str, int],
    wait_any: bool = False,
) -> dict[str, str]:
    results: dict[str, str] = {}
    executor = concurrent.futures.ThreadPoolExecutor(max_workers=len(names))
    try:
        submitted = {
            executor.submit(
                _wait_state,
                name,
                timeout,
                client=client,
                zcode=zcode,
                handles=handles,
                cancelled=cancelled,
            ): name
            for name in names
        }
        pending = set(submitted)
        cancelled_pending: set[str] = set()
        while pending and not stop["code"]:
            done, pending = concurrent.futures.wait(
                pending,
                timeout=POLL_INTERVAL_S,
                return_when=(
                    concurrent.futures.FIRST_COMPLETED
                    if wait_any
                    else concurrent.futures.ALL_COMPLETED
                ),
            )
            if wait_any and not stop["code"]:
                finished: list[tuple[str, str]] = []
                for future in done:
                    name = submitted[future]
                    value = _future_result(future)
                    if value != "timeout":
                        finished.append((name, value))
                if finished:
                    results.update(finished)
                    cancelled_pending = {submitted[future] for future in pending}
                    cancelled.set()
                    handles.terminate_for(cancelled_pending)
                    deadline = time.monotonic() + CANCEL_GRACE_S
                    while time.monotonic() < deadline and handles.any_alive():
                        time.sleep(0.01)
                    handles.kill_all()
                    break
        if stop["code"]:
            cancelled.set()
            handles.terminate_all()
            deadline = time.monotonic() + CANCEL_GRACE_S
            while time.monotonic() < deadline and handles.any_alive():
                time.sleep(0.01)
            handles.kill_all()
        for future, name in submitted.items():
            value = _future_result(future)
            results[name] = (
                "still_working" if name in cancelled_pending and value == "timeout" else value
            )
    finally:
        handles.kill_all()
        executor.shutdown(wait=True)
    return results


def wait_one(
    name: str,
    timeout: int,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> str:
    handles = _Handles()
    cancelled = threading.Event()
    stop = {"code": 0}
    previous = _install_handlers(stop, handles)
    verify.begin_cancellation()
    try:
        results = _wait_phase(
            [name],
            timeout,
            client=client,
            zcode=zcode,
            handles=handles,
            cancelled=cancelled,
            stop=stop,
        )
        verify.raise_if_cancelled()
        if stop["code"]:
            raise SystemExit(stop["code"])
        result = results.get(name, "err:wait failed")
        if result.startswith("err:"):
            raise HdError(result[len("err:") :])
        if result == "timeout":
            return still_working(name, "", client=client, zcode=zcode)
        verify.raise_if_cancelled()
        output = finish(name, timeout, client=client, zcode=zcode)
        verify.raise_if_cancelled()
        return output
    finally:
        handles.kill_all()
        verify.end_cancellation()
        _restore_handlers(previous)


def _install_handlers(
    stop: dict[str, int],
    handles: _Handles,
) -> dict[int, Any]:
    if threading.current_thread() is not threading.main_thread():
        return {}

    def handler(signum: int, frame: FrameType | None) -> None:
        if not stop["code"]:
            stop["code"] = SIGNAL_CODES.get(signum, 143)
        verify.note_cancellation(signum)

    previous: dict[int, Any] = {}
    for signum in SIGNAL_CODES:
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, handler)
        except (ValueError, OSError):
            previous.pop(signum, None)
    return previous


def _restore_handlers(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        try:
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)
        except (ValueError, OSError):
            continue


def _parse(arguments: Sequence[str]) -> tuple[list[str], int, bool]:
    timeout = DEFAULT_TIMEOUT_MS
    names: list[str] = []
    wait_any = False
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value == "--any":
            wait_any = True
            index += 1
        elif value == "--timeout":
            if index + 1 >= len(arguments) or not arguments[index + 1].isdigit():
                _usage()
            timeout = int(arguments[index + 1])
            index += 2
        elif value.startswith("-"):
            _usage()
        else:
            if value in names:
                raise HdError(f"duplicate agent name in wait: {value}")
            names.append(value)
            index += 1
    if not names:
        _usage()
    return names, timeout, wait_any


def _settle_finished(
    names: Sequence[str],
    timeout: int,
    results: dict[str, str],
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> tuple[list[str], int, set[str]]:
    parts: list[str] = []
    overall_rc = 0
    still_open: set[str] = set()
    for name in names:
        verify.raise_if_cancelled()
        parts.append(f"=== {name} ===")
        try:
            value = results.get(name, "err:wait failed")
            if value == "timeout":
                parts.append(still_working(name, "", client=client, zcode=zcode))
                still_open.add(name)
            elif value.startswith("err:"):
                publish_notify_progress(name, client=client, zcode=zcode)
                print(f"hd: {value[len('err:') :]}", file=sys.stderr)
                overall_rc = 1
            else:
                settled = finish(name, timeout, client=client, zcode=zcode)
                parts.append(settled)
                if not state.exists(name, "ask-end") and "STATUS: still_working" in settled:
                    still_open.add(name)
        except HdError as error:
            print(f"hd: {error}", file=sys.stderr)
            overall_rc = 1
        except Exception as error:
            print(f"hd: {error}", file=sys.stderr)
            overall_rc = 1
    return parts, overall_rc, still_open


def _emit(parts: Sequence[str], overall_rc: int) -> str:
    output = "\n".join(part.rstrip("\n") for part in parts)
    if overall_rc:
        sys.stdout.write(output + "\n")
        sys.stdout.flush()
        raise SystemExit(overall_rc)
    return output


def _settle_batch(
    names: Sequence[str],
    timeout: int,
    results: dict[str, str],
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> str:
    parts, overall_rc, _still_open = _settle_finished(
        names, timeout, results, client=client, zcode=zcode
    )
    return _emit(parts, overall_rc)


def _settle_any(
    names: Sequence[str],
    timeout: int,
    results: dict[str, str],
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> str:
    finished = [
        name
        for name in names
        if results.get(name, "err:wait failed") not in ("timeout", "still_working")
    ]
    pending = {name for name in names if name not in finished}
    if not finished:
        return _settle_batch(names, timeout, results, client=client, zcode=zcode)
    parts, overall_rc, still_open = _settle_finished(
        finished, timeout, results, client=client, zcode=zcode
    )
    remaining = [name for name in names if name in pending or name in still_open]
    for name in remaining:
        publish_notify_progress(name, notify_wait_phase(name), client=client, zcode=zcode)
    if remaining:
        parts.append(f"--- still_working: {' '.join(remaining)}")
    return _emit(parts, overall_rc)


def cmd_wait(arguments: Sequence[str], client: HerdrClient, zcode: ZCodeAdapter) -> str:
    names, timeout, wait_any = _parse(arguments)
    if len(names) == 1:
        return wait_one(names[0], timeout, client=client, zcode=zcode)
    handles = _Handles()
    cancelled = threading.Event()
    stop = {"code": 0}
    previous = _install_handlers(stop, handles)
    verify.begin_cancellation()
    try:
        results = _wait_phase(
            names,
            timeout,
            client=client,
            zcode=zcode,
            handles=handles,
            cancelled=cancelled,
            stop=stop,
            wait_any=wait_any,
        )
        verify.raise_if_cancelled()
        if stop["code"]:
            raise SystemExit(stop["code"])
        if wait_any:
            return _settle_any(names, timeout, results, client=client, zcode=zcode)
        return _settle_batch(names, timeout, results, client=client, zcode=zcode)
    finally:
        handles.kill_all()
        verify.end_cancellation()
        _restore_handlers(previous)
