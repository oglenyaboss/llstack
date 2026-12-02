from __future__ import annotations

import concurrent.futures
import signal
import sys
import threading
import time
from collections.abc import Sequence
from types import FrameType
from typing import Any, NoReturn

from . import state, verify
from .ask import DEFAULT_TIMEOUT_MS, finish, still_working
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
        self._items: list[AgentWaitHandle] = []

    def add(self, handle: AgentWaitHandle) -> None:
        with self._lock:
            self._items.append(handle)

    def remove(self, handle: AgentWaitHandle) -> None:
        with self._lock:
            if handle in self._items:
                self._items.remove(handle)

    def snapshot(self) -> list[AgentWaitHandle]:
        with self._lock:
            return list(self._items)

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
    handles.add(handle)
    try:
        if cancelled.is_set():
            handle.cancel(grace_s=0)
            return "timeout"
        code = handle.wait()
        return "ready" if code == 0 else "timeout"
    finally:
        handles.remove(handle)


def _wait_phase(
    names: Sequence[str],
    timeout: int,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    handles: _Handles,
    cancelled: threading.Event,
    stop: dict[str, int],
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
        while pending and not stop["code"]:
            _done, pending = concurrent.futures.wait(pending, timeout=POLL_INTERVAL_S)
        if stop["code"]:
            cancelled.set()
            handles.terminate_all()
            deadline = time.monotonic() + CANCEL_GRACE_S
            while time.monotonic() < deadline and handles.any_alive():
                time.sleep(0.01)
            handles.kill_all()
        for future, name in submitted.items():
            try:
                results[name] = future.result()
            except Exception as error:
                results[name] = f"err:{error}"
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


def _parse(arguments: Sequence[str]) -> tuple[list[str], int]:
    timeout = DEFAULT_TIMEOUT_MS
    names: list[str] = []
    index = 0
    while index < len(arguments):
        value = arguments[index]
        if value == "--timeout":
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
    return names, timeout


def _settle_batch(
    names: Sequence[str],
    timeout: int,
    results: dict[str, str],
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> str:
    parts: list[str] = []
    overall_rc = 0
    for name in names:
        verify.raise_if_cancelled()
        parts.append(f"=== {name} ===")
        try:
            value = results.get(name, "err:wait failed")
            if value == "timeout":
                parts.append(still_working(name, "", client=client, zcode=zcode))
            elif value.startswith("err:"):
                print(f"hd: {value[len('err:') :]}", file=sys.stderr)
                overall_rc = 1
            else:
                parts.append(finish(name, timeout, client=client, zcode=zcode))
        except HdError as error:
            print(f"hd: {error}", file=sys.stderr)
            overall_rc = 1
        except Exception as error:
            print(f"hd: {error}", file=sys.stderr)
            overall_rc = 1
    output = "\n".join(part.rstrip("\n") for part in parts)
    if overall_rc:
        sys.stdout.write(output + "\n")
        sys.stdout.flush()
        raise SystemExit(overall_rc)
    return output


def cmd_wait(arguments: Sequence[str], client: HerdrClient, zcode: ZCodeAdapter) -> str:
    names, timeout = _parse(arguments)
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
        )
        verify.raise_if_cancelled()
        if stop["code"]:
            raise SystemExit(stop["code"])
        return _settle_batch(names, timeout, results, client=client, zcode=zcode)
    finally:
        handles.kill_all()
        verify.end_cancellation()
        _restore_handlers(previous)
