from __future__ import annotations

import errno
import fcntl
import os
import time
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

from . import verify
from .errors import HdError

POLL_INTERVAL_S = 0.1
ADMIT_TIMEOUT_S = 10.0
REVIEW_TIMEOUT_S = 10.0
SETTLE_TIMEOUT_S = 60.0
JOURNAL_TIMEOUT_S = 10.0
ADMIT_BUSY = "cannot ask: another ask is being admitted in this run"
REVIEW_BUSY = "cannot ask reviewer: review ledger is busy"
JOURNAL_BUSY = "journal lock is busy"


class FileLock:
    def __init__(self, lock_file: Path, message: str, timeout_s: float) -> None:
        self.lock_file = lock_file
        self.message = message
        self.timeout_s = timeout_s
        self._fd: int | None = None

    def acquire(self, *, check_cancel: Callable[[], None] | None = None) -> None:
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(self.lock_file, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            if check_cancel is not None:
                check_cancel()
            deadline = time.monotonic() + self.timeout_s
            while True:
                try:
                    fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN):
                        raise
                else:
                    if check_cancel is not None:
                        try:
                            check_cancel()
                        except BaseException:
                            self.release()
                            raise
                    return
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise HdError(self.message)
                if check_cancel is not None:
                    check_cancel()
                time.sleep(min(POLL_INTERVAL_S, remaining))
        except BaseException:
            self.release()
            raise

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)
            self._fd = None


@contextmanager
def _locked(lock_file: Path, message: str, timeout_s: float) -> Iterator[Path]:
    lock = FileLock(lock_file, message, timeout_s)
    lock.acquire()
    try:
        yield lock.lock_file
    finally:
        lock.release()


def admit_lock(
    run_dir: str | Path, *, timeout_s: float = ADMIT_TIMEOUT_S
) -> AbstractContextManager[Path]:
    return _locked(Path(run_dir) / ".admit.flock", ADMIT_BUSY, timeout_s)


def review_lock(
    run_root: str | Path, *, timeout_s: float = REVIEW_TIMEOUT_S
) -> AbstractContextManager[Path]:
    return _locked(Path(run_root) / ".review.flock", REVIEW_BUSY, timeout_s)


def settle_lock(
    run_dir: str | Path, name: str, *, timeout_s: float = SETTLE_TIMEOUT_S
) -> AbstractContextManager[Path]:
    return _locked(
        Path(run_dir) / f"{name}.settle.flock",
        f"another process is settling {name}",
        timeout_s,
    )


@contextmanager
def journal_lock(run_root: str | Path, *, timeout_s: float = JOURNAL_TIMEOUT_S) -> Iterator[Path]:
    lock = FileLock(Path(run_root) / ".journal.flock", JOURNAL_BUSY, timeout_s)
    try:
        lock.acquire(check_cancel=verify.raise_if_cancelled)
    except HdError as error:
        raise TimeoutError(str(error)) from None
    try:
        yield lock.lock_file
    finally:
        lock.release()
