from __future__ import annotations

import contextlib
import signal
import sys
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn

from . import env as environment
from . import state, verify
from .ask import (
    DEFAULT_TIMEOUT_MS,
    _DeadlineExceeded,
    dispatch_pending_prompt,
    finish,
    record_wait_timeout,
    still_working,
)
from .errors import HdError
from .locks import settle_lock
from .transport import TurnResult, WaitHandle, WorkerTransport

SIGNAL_CODES: dict[int, int] = {
    signal.SIGTERM: 143,
    signal.SIGINT: 130,
    signal.SIGHUP: 129,
}
POLL_S = 0.05


def _usage() -> NoReturn:
    from .cli import usage

    usage()


def _install_handlers(stop: dict[str, int]) -> dict[int, Any]:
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


def _synthetic_turn(name: str, transport: WorkerTransport) -> TurnResult:
    from .ask import _wait_turn

    result = _wait_turn(name, time.monotonic() + 60.0, transport)
    assert result is not None
    return result


def _dispatch_pending(name: str, transport: WorkerTransport, deadline: float) -> bool:
    if state.exists(name, "ask-end") or time.monotonic() >= deadline:
        return False
    with settle_lock(environment.run_dir(), name):
        if state.exists(name, "ask-end") or time.monotonic() >= deadline:
            return False
        try:
            return dispatch_pending_prompt(name, transport=transport, deadline=deadline)
        except _DeadlineExceeded:
            return False


def _legacy_synthetic(name: str, transport: WorkerTransport, run_dir: Path) -> bool:
    return state.exists(name, "ask-start") and transport.probe(run_dir, name) == "dead"


def _poll(
    names: Sequence[str],
    deadline: float,
    *,
    transport: WorkerTransport,
    wait_any: bool,
    stop: dict[str, int],
) -> tuple[dict[str, TurnResult], dict[str, HdError]]:
    run_dir = environment.run_dir()
    handles: dict[str, WaitHandle] = {}
    ready: dict[str, TurnResult] = {}
    errors: dict[str, HdError] = {}
    pending: list[str] = []
    for name in names:
        if state.exists(name, "ask-end"):
            continue
        if state.read_pending(name) is not None:
            try:
                dispatched = _dispatch_pending(name, transport, deadline)
            except HdError as error:
                errors[name] = error
                continue
            if dispatched:
                new_turn_id = state.read_turn_id(name)
                if new_turn_id is not None:
                    handles[name] = transport.wait_handle(run_dir, name, new_turn_id)
                    pending.append(name)
                    continue
            if state.read_pending(name) is not None:
                pending.append(name)
                continue
        turn_id = state.read_turn_id(name)
        if turn_id is None and not _legacy_synthetic(name, transport, run_dir):
            # No ask yet, or a live ask whose turn-id is being published.
            pending.append(name)
            continue
        if turn_id is None:
            try:
                ready[name] = _synthetic_turn(name, transport)
            except HdError as error:
                errors[name] = error
        else:
            handles[name] = transport.wait_handle(run_dir, name, turn_id)
            pending.append(name)
    try:
        while pending and not stop["code"]:
            # Refresh handle-less names: a turn may be published while waiting.
            for name in list(pending):
                if name in handles:
                    continue
                if state.exists(name, "ask-end"):
                    pending.remove(name)
                    continue
                if state.read_pending(name) is not None:
                    try:
                        dispatched = _dispatch_pending(name, transport, deadline)
                    except HdError as error:
                        errors[name] = error
                        pending.remove(name)
                        continue
                    if dispatched:
                        refreshed_id = state.read_turn_id(name)
                        if refreshed_id is not None:
                            handles[name] = transport.wait_handle(run_dir, name, refreshed_id)
                        continue
                    if state.read_pending(name) is not None:
                        continue
                refreshed_id = state.read_turn_id(name)
                if refreshed_id is not None:
                    handles[name] = transport.wait_handle(run_dir, name, refreshed_id)
                elif _legacy_synthetic(name, transport, run_dir):
                    pending.remove(name)
                    try:
                        ready[name] = _synthetic_turn(name, transport)
                    except HdError as error:
                        errors[name] = error
            if not pending:
                break
            if deadline - time.monotonic() <= 0:
                break
            progressed = False
            iteration_start = time.monotonic()
            for name in list(pending):
                handle = handles.get(name)
                if handle is None:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = handle.wait(timeout_s=min(POLL_S, remaining))
                if result is not None:
                    ready[name] = result
                    pending.remove(name)
                    progressed = True
            if pending and not progressed:
                elapsed = time.monotonic() - iteration_start
                if elapsed < POLL_S:
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(POLL_S, remaining))
    finally:
        for handle in handles.values():
            with contextlib.suppress(Exception):
                handle.cancel()
    return ready, errors


def wait_one(
    name: str,
    timeout: int,
    *,
    transport: WorkerTransport,
    deadline: float | None = None,
) -> str:
    deadline = time.monotonic() + timeout / 1000.0 if deadline is None else deadline
    expected_ask_id = state.read_ask_id(name)
    stop = {"code": 0}
    previous = _install_handlers(stop)
    verify.begin_cancellation()
    try:
        ready, errors = _poll([name], deadline, transport=transport, wait_any=False, stop=stop)
        if name in errors:
            raise errors[name]
        verify.raise_if_cancelled()
        if stop["code"]:
            raise SystemExit(stop["code"])
        if not expected_ask_id:
            expected_ask_id = state.read_ask_id(name)
        if name not in ready:
            if state.exists(name, "ask-end"):
                return finish(
                    name,
                    timeout,
                    transport=transport,
                    deadline=deadline,
                    expected_ask_id=expected_ask_id,
                )
            record_wait_timeout(name, expected_ask_id)
            return still_working(name, "", transport=transport)
        turn = ready[name]
        return finish(
            name,
            timeout,
            transport=transport,
            deadline=deadline,
            turn=turn,
            expected_ask_id=expected_ask_id,
        )
    finally:
        verify.end_cancellation()
        _restore_handlers(previous)


def cmd_wait(arguments: Sequence[str], transport: WorkerTransport) -> str:
    names, timeout, wait_any = _parse(arguments)
    deadline = time.monotonic() + timeout / 1000.0
    if len(names) == 1:
        return wait_one(names[0], timeout, transport=transport, deadline=deadline)
    expected_ask_ids = {name: state.read_ask_id(name) for name in names}
    stop = {"code": 0}
    previous = _install_handlers(stop)
    verify.begin_cancellation()
    run_dir = environment.run_dir()
    handles: dict[str, WaitHandle] = {}
    pending: list[str] = []
    outputs: dict[str, str] = {}
    errors: dict[str, str] = {}
    still_open: set[str] = set()
    settled_names: list[str] = []

    def settle_ready(name: str, turn: TurnResult) -> None:
        verify.raise_if_cancelled()
        settled_names.append(name)
        try:
            settled = finish(
                name,
                timeout,
                transport=transport,
                deadline=deadline,
                turn=turn,
                expected_ask_id=expected_ask_ids[name],
            )
        except HdError as error:
            errors[name] = str(error)
            return
        except Exception as error:
            errors[name] = str(error)
            return
        outputs[name] = settled
        if not state.exists(name, "ask-end") and (
            "STATUS: still_working" in settled or settled.startswith("STATUS: blocked_ui")
        ):
            still_open.add(name)

    def refresh_handleless() -> None:
        for name in list(pending):
            if name in handles:
                continue
            if state.read_pending(name) is not None:
                try:
                    dispatched = _dispatch_pending(name, transport, deadline)
                except HdError as error:
                    errors[name] = str(error)
                    settled_names.append(name)
                    pending.remove(name)
                    continue
                if dispatched:
                    refreshed_id = state.read_turn_id(name)
                    if refreshed_id is not None:
                        handles[name] = transport.wait_handle(run_dir, name, refreshed_id)
                    continue
                if state.read_pending(name) is not None:
                    continue
            if state.exists(name, "ask-end"):
                pending.remove(name)
                settled_names.append(name)
                try:
                    outputs[name] = finish(
                        name,
                        timeout,
                        transport=transport,
                        deadline=deadline,
                        expected_ask_id=expected_ask_ids[name],
                    )
                except Exception as error:
                    errors[name] = str(error)
                continue
            refreshed_id = state.read_turn_id(name)
            if refreshed_id is not None:
                handles[name] = transport.wait_handle(run_dir, name, refreshed_id)
            elif _legacy_synthetic(name, transport, run_dir):
                pending.remove(name)
                try:
                    turn = _synthetic_turn(name, transport)
                except HdError as error:
                    errors[name] = str(error)
                    settled_names.append(name)
                    continue
                settle_ready(name, turn)

    def drain_ready() -> None:
        changed = True
        while changed:
            changed = False
            refresh_handleless()
            for name in list(pending):
                handle = handles.get(name)
                if handle is None:
                    continue
                result = handle.wait(timeout_s=0.0)
                if result is not None:
                    pending.remove(name)
                    settle_ready(name, result)
                    changed = True

    try:
        for name in names:
            if state.exists(name, "ask-end"):
                settled_names.append(name)
                try:
                    outputs[name] = finish(
                        name,
                        timeout,
                        transport=transport,
                        deadline=deadline,
                        expected_ask_id=expected_ask_ids[name],
                    )
                except Exception as error:
                    errors[name] = str(error)
                continue
            if state.read_pending(name) is not None:
                try:
                    dispatched = _dispatch_pending(name, transport, deadline)
                except HdError as error:
                    errors[name] = str(error)
                    settled_names.append(name)
                    continue
                if dispatched:
                    new_turn_id = state.read_turn_id(name)
                    if new_turn_id is not None:
                        handles[name] = transport.wait_handle(run_dir, name, new_turn_id)
                        pending.append(name)
                        continue
                if state.read_pending(name) is not None:
                    pending.append(name)
                    continue
            turn_id = state.read_turn_id(name)
            if turn_id is None and not _legacy_synthetic(name, transport, run_dir):
                pending.append(name)
                continue
            if turn_id is None:
                try:
                    turn = _synthetic_turn(name, transport)
                except HdError as error:
                    errors[name] = str(error)
                    settled_names.append(name)
                    continue
                settle_ready(name, turn)
            else:
                handles[name] = transport.wait_handle(run_dir, name, turn_id)
                pending.append(name)
        # --any: an initially ready/settled result is already a winner; do
        # not wait for streaming peers to time out.
        while pending and not stop["code"] and not (wait_any and settled_names):
            refresh_handleless()
            if wait_any and settled_names:
                break
            if not pending:
                break
            if deadline - time.monotonic() <= 0:
                break
            progressed: list[tuple[str, TurnResult]] = []
            iteration_start = time.monotonic()
            for name in list(pending):
                handle = handles.get(name)
                if handle is None:
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                result = handle.wait(timeout_s=min(POLL_S, remaining))
                if result is not None:
                    pending.remove(name)
                    progressed.append((name, result))
            if progressed and wait_any:
                for name in list(pending):
                    handle = handles.get(name)
                    if handle is None:
                        continue
                    result = handle.wait(timeout_s=0.0)
                    if result is not None:
                        pending.remove(name)
                        progressed.append((name, result))
                for name, result in progressed:
                    settle_ready(name, result)
                break
            if progressed:
                for name, result in progressed:
                    settle_ready(name, result)
                continue
            if pending and time.monotonic() - iteration_start < POLL_S:
                remaining = deadline - time.monotonic()
                if remaining > 0:
                    time.sleep(min(POLL_S, remaining))
        if wait_any and settled_names:
            drain_ready()
        verify.raise_if_cancelled()
        if stop["code"]:
            raise SystemExit(stop["code"])
        if wait_any and settled_names and len(settled_names) < len(names):
            settling = [name for name in names if name in settled_names]
        else:
            settling = list(names)
        parts: list[str] = []
        overall_rc = 0
        for name in settling:
            parts.append(f"=== {name} ===")
            if name in errors:
                print(f"hd: {errors[name]}", file=sys.stderr)
                overall_rc = 1
                continue
            if name in outputs:
                parts.append(outputs[name])
            else:
                record_wait_timeout(name, expected_ask_ids[name])
                parts.append(still_working(name, "", transport=transport))
                still_open.add(name)
        if wait_any and settled_names and len(settling) < len(names):
            losers = [name for name in names if name not in settling or name in still_open]
            if losers:
                parts.append(f"--- still_working: {' '.join(losers)}")
        output = "\n".join(part.rstrip("\n") for part in parts)
        if overall_rc:
            sys.stdout.write(output + "\n")
            sys.stdout.flush()
            raise SystemExit(overall_rc)
        return output
    finally:
        for handle in handles.values():
            with contextlib.suppress(Exception):
                handle.cancel()
        verify.end_cancellation()
        _restore_handlers(previous)
