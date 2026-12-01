from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from types import FrameType
from typing import Any

RELEASE_TIMEOUT_S = 2.0
TERMINATE_TIMEOUT_S = 2.0
REPORT_SOURCE = "llstack:zcode"
REPORT_AGENT = "zcode"
SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


class _Stopped(Exception):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return ""


def _fails(message: str) -> int:
    sys.stderr.write(f"zcode-launch: {message}\n")
    return 1


def _write_private(path: Path, value: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(value + "\n")
    os.chmod(path, 0o600)


def _environment(state: Path, profile: Path) -> dict[str, str]:
    environment = dict(os.environ)
    environment.update(
        HOME=str(profile),
        USERPROFILE=str(profile),
        ZCODE_DATA_BASE_DIR=str(profile),
        ZCODE_PERSONAL_PROVIDER_CONFIG_FILE=str(profile / ".zcode" / "v2" / "provider_config.json"),
        ZCODE_SESSION_DB_PATH=str(state / "db" / "db.sqlite"),
        ZCODE_STORAGE_DIR=str(state / "storage"),
        ZCODE_LOG_DIR=str(state / "log"),
    )
    return environment


def _arguments(state: Path, cwd: str) -> list[str]:
    arguments = [
        "--locale",
        "en-US",
        "--mode",
        "yolo",
        "--workflow-mode",
        "disabled",
        "--cwd",
        cwd,
    ]
    session = _read(state / "session-id")
    if session:
        arguments += ["--resume", session]
    disallowed = _read(state / "disallowed")
    if disallowed:
        arguments += ["--disallowed-tools", disallowed]
    return arguments


def _release() -> None:
    if os.environ.get("HERDR_ENV") != "1":
        return
    pane = os.environ.get("HERDR_PANE_ID", "")
    if not pane:
        return
    binary = os.environ.get("HERDR_BIN_PATH") or "herdr"
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            [
                binary,
                "pane",
                "release-agent",
                "--source",
                REPORT_SOURCE,
                "--agent",
                REPORT_AGENT,
                pane,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=RELEASE_TIMEOUT_S,
        )


def _supervise(child: subprocess.Popen[bytes]) -> int:
    try:
        returncode = child.wait()
    except _Stopped as stopped:
        with contextlib.suppress(OSError):
            child.send_signal(stopped.signum)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=TERMINATE_TIMEOUT_S)
        if child.poll() is None:
            child.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=TERMINATE_TIMEOUT_S)
        return 128 + stopped.signum
    return returncode if returncode >= 0 else 128 - returncode


def main(argv: Sequence[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else list(argv)
    raw = arguments[0] if arguments else ""
    if not raw or not Path(raw).is_dir():
        return _fails("missing state directory")
    state = Path(raw).resolve()
    binary = _read(state / "zcode-bin")
    if not binary or not os.access(binary, os.X_OK):
        return _fails("zcode executable is missing")
    cwd = _read(state / "cwd")
    if not cwd or not Path(cwd).is_dir():
        return _fails("working directory is missing")
    profile = state / "home"
    if not (profile / ".zcode" / "cli" / "config.json").is_file():
        return _fails("private config is missing")
    my_pid = os.getpid()
    marker = state / f"launcher-exit.{my_pid}"
    child: subprocess.Popen[bytes] | None = None
    code = 0
    handlers: dict[int, Any] = {}

    def stop(signum: int, frame: FrameType | None) -> None:
        raise _Stopped(signum)

    try:
        try:
            marker.unlink(missing_ok=True)
            _write_private(state / "launcher-pid", str(my_pid))
        except OSError:
            return _fails("could not write the launcher state")
        handlers = {signum: signal.signal(signum, stop) for signum in SIGNALS}
        try:
            child = subprocess.Popen(
                [binary, *_arguments(state, cwd)],
                cwd=cwd,
                env=_environment(state, profile),
            )
            code = _supervise(child)
        except _Stopped as stopped:
            code = 128 + stopped.signum
        except OSError:
            code = 127
        return code
    finally:
        for signum, previous in handlers.items():
            with contextlib.suppress(OSError, ValueError, TypeError):
                signal.signal(signum, previous)
        with contextlib.suppress(OSError):
            _write_private(marker, f"pid={my_pid} status={code}")
        _release()


if __name__ == "__main__":
    raise SystemExit(main())
