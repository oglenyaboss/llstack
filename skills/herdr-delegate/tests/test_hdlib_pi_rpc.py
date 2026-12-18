from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib import pi_rpc
from hdlib.errors import HdError
from hdlib.pi_rpc import RpcTransport
from hdlib.transport import (
    ProgressSinkSpec,
    ProgressTarget,
    TurnResult,
    WorkerLaunch,
    WorkerStatus,
)

SKILL = Path(__file__).resolve().parents[1]
PYFAKE = Path(__file__).resolve().parent / "pyfake"


@dataclass(frozen=True)
class RpcCase:
    fake_dir: Path
    base: Path
    run_dir: Path
    session_dir: Path
    cwd: Path


def _mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _pid_gone(pid: int) -> bool:
    proc = Path("/proc")
    if proc.is_dir():
        try:
            raw = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except (FileNotFoundError, ProcessLookupError):
            return True
        except OSError:
            return False
        close = raw.rfind(")")
        if close >= 0:
            fields = raw[close + 1 :].strip().split()
            if fields and fields[0] in ("Z", "X", "x"):
                return True
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _ancestor_pids() -> set[int]:
    result = {os.getpid()}
    pid = os.getpid()
    proc = Path("/proc")
    while pid > 1:
        try:
            raw = (proc / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            break
        close = raw.rfind(")")
        if close < 0:
            break
        fields = raw[close + 1 :].strip().split()
        if len(fields) < 2:
            break
        try:
            pid = int(fields[1])
        except ValueError:
            break
        if pid <= 1:
            break
        result.add(pid)
    return result


def _reap_processes_under(root: Path) -> None:
    pids: set[int] = set()
    for meta_path in root.rglob("*.meta.json"):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(meta, dict):
            for key in ("holder_pid", "pi_pid"):
                value = meta.get(key)
                if isinstance(value, int) and value > 1:
                    pids.add(value)
    proc = Path("/proc")
    excluded = _ancestor_pids()
    if proc.is_dir():
        root_text = str(root)
        try:
            entries = list(proc.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            if pid in excluded:
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="replace")
            except OSError:
                continue
            if root_text in cmdline and ("hdlib.pi_rpc" in cmdline or "--mode" in cmdline):
                pids.add(pid)
    pids.difference_update(excluded)
    live = [pid for pid in sorted(pids) if not _pid_gone(pid)]
    for pid in live:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + 2.0
    remaining = [pid for pid in live if not _pid_gone(pid)]
    while remaining and time.monotonic() < deadline:
        time.sleep(0.02)
        remaining = [pid for pid in live if not _pid_gone(pid)]
    for pid in remaining:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)
    deadline = time.monotonic() + 2.0
    remaining = [pid for pid in live if not _pid_gone(pid)]
    while remaining and time.monotonic() < deadline:
        time.sleep(0.02)
        remaining = [pid for pid in live if not _pid_gone(pid)]


@pytest.fixture(autouse=True)
def _reap_rpc_processes(tmp_path: Path) -> Iterator[None]:
    yield
    _reap_processes_under(tmp_path)


def wait_until(predicate: Callable[[], bool], label: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if predicate():
                return
        except Exception:
            pass
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {label}")


def make_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, label: str) -> RpcCase:
    base = tmp_path / label
    case = RpcCase(
        fake_dir=base / "fake",
        base=base,
        run_dir=base / "run",
        session_dir=base / "sessions",
        cwd=base / "work",
    )
    for directory in (case.fake_dir, case.run_dir, case.session_dir, case.cwd):
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FAKE_DIR", str(case.fake_dir))
    inherited_path = os.environ.get("PATH", os.defpath)
    monkeypatch.setenv("PATH", f"{PYFAKE}:{inherited_path}")
    return case


def make_launch(
    case: RpcCase,
    name: str = "w1",
    *,
    sink: ProgressSinkSpec | None = None,
    extra_env: tuple[tuple[str, str], ...] = (),
    resume_session: Path | None = None,
    extensions: tuple[Path, ...] = (),
    thinking: str | None = None,
) -> WorkerLaunch:
    role = case.base / "role.md"
    role.parent.mkdir(parents=True, exist_ok=True)
    if not role.exists():
        role.write_text("worker role\n", encoding="utf-8")
    return WorkerLaunch(
        run_dir=case.run_dir,
        name=name,
        cwd=case.cwd,
        model="prov/m1",
        thinking=thinking,
        tools=("read", "write"),
        system_prompts=(role,),
        extensions=extensions,
        session_dir=case.session_dir,
        resume_session=resume_session,
        extra_env=extra_env,
        progress_target=None,
        progress_sink=sink or ProgressSinkSpec(kind="none", run_root=str(case.base)),
    )


def read_meta(case: RpcCase, name: str = "w1") -> dict[str, Any]:
    parsed: Any = json.loads((case.run_dir / f"{name}.meta.json").read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return parsed


def write_fixture(case: RpcCase, events: list[dict[str, Any]]) -> None:
    text = "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)
    (case.fake_dir / "rpc-fixture.jsonl").write_text(text, encoding="utf-8")


def assistant(text: str, stop: str = "stop", error: str | None = None) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        "stopReason": stop,
    }
    if error is not None:
        message["errorMessage"] = error
    return {"type": "message_end", "message": message}


def write_hook(case: RpcCase, *, delay: float, text: str, tool: str | None = None) -> None:
    lines = [
        "#!/usr/bin/env python3",
        "import json",
        "import sys",
        "import time",
        "sys.stdin.readline()",
    ]
    if tool is not None:
        lines.append(
            "print(json.dumps({'type': 'tool_execution_start', 'toolName': "
            + repr(tool)
            + "}), flush=True)"
        )
    lines.append(f"time.sleep({delay!r})")
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
        "stopReason": "stop",
    }
    lines.append(
        "print(json.dumps({'type': 'message_end', 'message': " + repr(message) + "}), flush=True)"
    )
    lines.append("print(json.dumps({'type': 'agent_settled'}), flush=True)")
    hook = case.fake_dir / "on-rpc-prompt"
    hook.write_text("\n".join(lines) + "\n", encoding="utf-8")
    hook.chmod(0o755)


def jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in path.read_bytes().split(b"\n"):
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            continue
        parsed = json.loads(line.decode("utf-8"))
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def agent_dir(case: RpcCase) -> Path:
    candidates = sorted((case.fake_dir / "agents").glob("*"))
    assert candidates, "fake pi wrote no agent dir"
    return candidates[0]


def identity_of(pid: int) -> tuple[str, str]:
    if not Path("/proc").is_dir():
        pytest.skip("PID identity capture needs /proc")
    raw_stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
    close = raw_stat.rfind(")")
    fields = raw_stat[close + 1 :].strip().split()
    starttime = fields[19]
    cmdline = (
        (Path("/proc") / str(pid) / "cmdline")
        .read_bytes()
        .decode("utf-8", errors="replace")
        .replace("\0", " ")
        .strip()
    )
    return starttime, cmdline


def pids_with_cmdline_needle(needle: str) -> list[int]:
    found: list[int] = []
    proc = Path("/proc")
    if not proc.is_dir():
        return found
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == os.getpid():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        if needle in cmdline:
            found.append(int(entry.name))
    return sorted(found)


def dead_pid() -> int:
    process = subprocess.Popen(["sleep", "30"])
    pid = process.pid
    process.terminate()
    process.wait(timeout=5)
    return pid


def _patch_no_proc(monkeypatch: pytest.MonkeyPatch) -> None:
    original_is_dir = Path.is_dir

    def fake_is_dir(self: Path) -> bool:
        if str(self) == "/proc":
            return False
        return original_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", fake_is_dir)


def _patch_ps_stdout(
    monkeypatch: pytest.MonkeyPatch, stdout: str
) -> tuple[list[list[str]], list[Any]]:
    calls: list[list[str]] = []
    envs: list[Any] = []

    def fake_run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(args[0]))
        envs.append(kwargs.get("env"))
        return subprocess.CompletedProcess[str](
            args=list(args[0]), returncode=0, stdout=stdout, stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls, envs


def test_identity_of_ps_alive_macos_row(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_no_proc(monkeypatch)
    calls, envs = _patch_ps_stdout(
        monkeypatch,
        "Ss Mon Jan  1 00:00:00 2024 1234 /usr/bin/python3 holder\n",
    )
    state, starttime, cmdline, pgid = pi_rpc._identity_of(4242)
    assert state == "alive"
    assert starttime == "Mon Jan 1 00:00:00 2024"
    assert cmdline == "/usr/bin/python3 holder"
    assert pgid == 1234
    assert "state=,lstart=,pgid=,command=" in calls[0]
    assert envs[0]["LC_ALL"] == "C"


def test_identity_of_ps_zombie_defunct(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_no_proc(monkeypatch)
    _, envs = _patch_ps_stdout(
        monkeypatch,
        "Z+ Mon Jan  1 00:00:00 2024 1234 <defunct>\n",
    )
    assert pi_rpc._identity_of(4242) == ("dead", "", "", 1234)
    assert envs[0]["LC_ALL"] == "C"


def test_identity_of_ps_zombie_empty_command(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_no_proc(monkeypatch)
    _, envs = _patch_ps_stdout(monkeypatch, "Z Mon Jan  1 00:00:00 2024 1234\n")
    assert pi_rpc._identity_of(4242) == ("dead", "", "", 1234)
    assert envs[0]["LC_ALL"] == "C"


def test_ps_bin_fallback_to_bin_ps(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_ps(name: str, *args: Any, **kwargs: Any) -> None:
        return None

    original_is_file = Path.is_file

    def fake_is_file(self: Path) -> bool:
        if str(self) == "/bin/ps":
            return True
        return original_is_file(self)

    monkeypatch.setattr(shutil, "which", no_ps)
    monkeypatch.setattr(Path, "is_file", fake_is_file)
    assert pi_rpc._ps_bin() == "/bin/ps"


def run_turn(transport: RpcTransport, case: RpcCase, text: str = "go", name: str = "w1") -> Any:
    turn_id = transport.prompt(case.run_dir, name, text)
    result = transport.wait_handle(case.run_dir, name, turn_id).wait(timeout_s=5.0)
    assert result is not None
    return result


def test_rpc_spawn_permissions_env_argv_and_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r1-normal")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_SOCKET_PATH", "/tmp/socket-here")
    monkeypatch.setenv("HERDR_PANE_ID", "p1")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "ws1")
    monkeypatch.setenv("HERDR_TAB_ID", "tab1")
    monkeypatch.setenv("HC_TERMINAL_ID", "t2")
    monkeypatch.setenv("HD_SESSION", "s1")
    extension = case.base / "ext.ts"
    launch = make_launch(
        case,
        extensions=(extension,),
        thinking="high",
        extra_env=(("HERDR_SOCKET_PATH", "/nope"), ("HD_SESSION", "bad"), ("FAKE_EXTRA", "yes")),
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    old_umask = os.umask(0)
    try:
        status = transport.spawn(launch)
    finally:
        os.umask(old_umask)
    try:
        assert status.liveness == "alive"
        assert status.state == "idle"
        assert status.generation == 1
        meta = read_meta(case)
        sock_path = Path(str(meta["sock_path"]))
        assert _mode_of(case.run_dir) == 0o700
        assert _mode_of(sock_path.parent) == 0o700
        assert _mode_of(sock_path) == 0o600
        assert _mode_of(case.run_dir / "w1.meta.json") == 0o600
        assert _mode_of(case.run_dir / "w1.rpc.log") == 0o600
        assert _mode_of(case.run_dir / "w1.lock") == 0o600
        session_file = Path(str(meta["session_file"]))
        assert session_file.is_file()
        assert _mode_of(session_file) == 0o600
        argv = json.loads((agent_dir(case) / "argv.json").read_text(encoding="utf-8"))
        assert argv == [
            "--mode",
            "rpc",
            "--no-extensions",
            "-e",
            str(extension),
            "--session",
            str(session_file),
            "--model",
            "prov/m1",
            "--thinking",
            "high",
            "--tools",
            "read,write",
            "--append-system-prompt",
            str(case.base / "role.md"),
        ]
        env = json.loads((agent_dir(case) / "env.json").read_text(encoding="utf-8"))
        for key in (
            "HERDR_ENV",
            "HERDR_SOCKET_PATH",
            "HERDR_PANE_ID",
            "HERDR_WORKSPACE_ID",
            "HERDR_TAB_ID",
            "HC_TERMINAL_ID",
            "HD_SESSION",
        ):
            assert key not in env, key
        assert env["PI_PROGRAM_STATUS"] == "0"
        assert env["FAKE_EXTRA"] == "yes"
        with pytest.raises(HdError):
            transport.spawn(launch)
        result = run_turn(transport, case, "hello")
        assert result.status == "done"
        assert _mode_of(case.run_dir / "w1.turn.json") == 0o600
        transport.ack_turn(case.run_dir, "w1", result.turn_id)
        assert not (case.run_dir / "w1.turn.json").exists()
    finally:
        transport.stop(case.run_dir, "w1")
    assert transport.probe(case.run_dir, "w1") == "dead"


def test_rpc_spawn_long_socket_path_permissions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    long_run = tmp_path / ("a" * 45) / ("b" * 45) / "runlong"
    case = RpcCase(
        fake_dir=tmp_path / "fake-long",
        base=tmp_path,
        run_dir=long_run,
        session_dir=tmp_path / "sessions-long",
        cwd=tmp_path / "work-long",
    )
    for directory in (case.fake_dir, case.session_dir, case.cwd, long_run):
        directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FAKE_DIR", str(case.fake_dir))
    monkeypatch.setenv("PATH", f"{PYFAKE}:{os.environ.get('PATH', os.defpath)}")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    old_umask = os.umask(0)
    try:
        status = transport.spawn(make_launch(case))
    finally:
        os.umask(old_umask)
    try:
        assert status.liveness == "alive"
        meta = read_meta(case)
        sock_path = Path(str(meta["sock_path"]))
        assert len(str(case.run_dir / "w1.rpc.sock").encode("utf-8")) > 96
        assert len(str(sock_path).encode("utf-8")) <= 96
        assert _mode_of(sock_path.parent) == 0o700
        assert _mode_of(case.run_dir) == 0o700
        assert _mode_of(sock_path) == 0o600
        assert _mode_of(case.run_dir / "w1.meta.json") == 0o600
        assert _mode_of(case.run_dir / "w1.rpc.log") == 0o600
        assert _mode_of(Path(str(meta["session_file"]))) == 0o600
    finally:
        transport.stop(case.run_dir, "w1")


def test_rpc_spawn_symlink_run_dir_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_case(tmp_path, monkeypatch, "r1-symlink")
    real_run = case.base / "real-run"
    real_run.mkdir()
    link_run = case.base / "link-run"
    link_run.symlink_to(real_run, target_is_directory=True)
    launch = replace(make_launch(case), run_dir=link_run)
    transport = RpcTransport(startup_timeout_s=2.0, stop_timeout_s=0.5)
    with pytest.raises(HdError):
        transport.spawn(launch)


def test_rpc_resume_session_argv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_case(tmp_path, monkeypatch, "r1-resume")
    resume = case.base / "resume.jsonl"
    resume.write_text('{"type": "message"}\n', encoding="utf-8")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    try:
        status = transport.spawn(make_launch(case, resume_session=resume))
        assert status.session_file == str(resume)
        argv = json.loads((agent_dir(case) / "argv.json").read_text(encoding="utf-8"))
        assert argv[argv.index("--session") + 1] == str(resume)
        assert read_meta(case)["session_file"] == str(resume)
    finally:
        transport.stop(case.run_dir, "w1")


def test_rpc_startup_timeout_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_case(tmp_path, monkeypatch, "r1-timeout")
    transport = RpcTransport(startup_timeout_s=0.5, stop_timeout_s=0.4)
    launch = make_launch(case, extra_env=(("FAKE_RPC_STALL_GET_STATE", "1"),))
    started = time.monotonic()
    with pytest.raises(HdError):
        transport.spawn(launch)
    assert time.monotonic() - started < 8.0
    assert not (case.run_dir / "w1.meta.json").exists()
    assert not pi_rpc._socket_path(case.run_dir, "w1").exists()
    sessions = sorted(case.session_dir.glob("*.jsonl"))
    assert len(sessions) == 1
    assert _mode_of(sessions[0]) == 0o600
    assert pids_with_cmdline_needle(str(sessions[0])) == []
    assert transport.probe(case.run_dir, "w1") == "dead"


def test_rpc_sigkill_holder_during_stalled_startup_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r2-stall-kill")
    transport = RpcTransport(startup_timeout_s=20.0, stop_timeout_s=0.5)
    stalled_launch = make_launch(
        case,
        extra_env=(("FAKE_RPC_STALL_GET_STATE", "1"), ("FAKE_RPC_IGNORE_EOF", "1")),
    )
    outcome: dict[str, Any] = {}

    def spawn_in_thread() -> None:
        try:
            outcome["status"] = transport.spawn(stalled_launch)
        except BaseException as error:  # noqa: B036 - capture for assertion below
            outcome["error"] = error

    thread = threading.Thread(target=spawn_in_thread)
    thread.start()
    old_pi_pid = 0
    try:

        def started_meta() -> bool:
            path = case.run_dir / "w1.meta.json"
            if not path.is_file():
                return False
            data = json.loads(path.read_text(encoding="utf-8"))
            return (
                isinstance(data, dict)
                and data.get("state") == "starting"
                and isinstance(data.get("pi_pid"), int)
                and isinstance(data.get("holder_pid"), int)
            )

        wait_until(started_meta, "starting meta with pi_pid")
        meta = read_meta(case)
        old_pi_pid = int(meta["pi_pid"])
        os.kill(int(meta["holder_pid"]), signal.SIGKILL)
        thread.join(timeout=15.0)
        assert not thread.is_alive()
        assert isinstance(outcome.get("error"), HdError)
        probe_result = transport.probe(case.run_dir, "w1")
        assert probe_result in ("alive", "unknown")
        assert probe_result != "dead"
        recovered = transport.spawn(make_launch(case))
        assert recovered.generation == int(meta["generation"]) + 1
        wait_until(lambda: _pid_gone(old_pi_pid), "stale pi reap", timeout=5.0)
        assert transport.probe(case.run_dir, "w1") == "alive"
    finally:
        if thread.is_alive():
            thread.join(timeout=2.0)
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_sigkill_holder_post_readiness_respawn_and_generation_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r2-post-ready-kill")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    launch = make_launch(case, extra_env=(("FAKE_RPC_IGNORE_EOF", "1"),))
    transport.spawn(launch)
    try:
        meta = read_meta(case)
        old_generation = int(meta["generation"])
        old_pi_pid = int(meta["pi_pid"])
        os.kill(int(meta["holder_pid"]), signal.SIGKILL)
        wait_until(lambda: transport.probe(case.run_dir, "w1") == "alive", "probe alive via pi")
        status = transport.spawn(launch)
        assert status.generation == old_generation + 1
        wait_until(lambda: _pid_gone(old_pi_pid), "old pi gone", timeout=5.0)
        new_meta = read_meta(case)
        new_sock = Path(str(new_meta["sock_path"]))
        assert pi_rpc._cleanup_if_generation(case.run_dir, "w1", old_generation) is False
        assert (case.run_dir / "w1.meta.json").is_file()
        assert new_sock.exists()
        assert read_meta(case)["generation"] == old_generation + 1
        assert transport.probe(case.run_dir, "w1") == "alive"
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_stop_refractory_child(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_case(tmp_path, monkeypatch, "r2-refractory-stop")
    write_fixture(
        case,
        [
            {"type": "message_start", "message": {"role": "assistant", "content": []}},
            {"ignore_eof": True},
        ],
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.4)
    transport.spawn(make_launch(case))
    meta = read_meta(case)
    pi_pid = int(meta["pi_pid"])
    try:
        transport.prompt(case.run_dir, "w1", "stay")
        assert transport.wait_handle(case.run_dir, "w1", 1).wait(timeout_s=0.3) is None
        started = time.monotonic()
        transport.stop(case.run_dir, "w1")
        assert time.monotonic() - started < 5.0
        wait_until(lambda: _pid_gone(pi_pid), "refractory pi gone", timeout=5.0)
        assert transport.probe(case.run_dir, "w1") == "dead"
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_probe_corrupt_and_transient_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r2-probe")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    (case.run_dir / "w1.meta.json").write_text("not json\n", encoding="utf-8")
    assert transport.probe(case.run_dir, "w1") == "unknown"
    (case.run_dir / "w1.meta.json").unlink()
    sleep_process = subprocess.Popen(["sleep", "30"])
    try:
        starttime, cmdline = identity_of(sleep_process.pid)
        meta: dict[str, Any] = {
            "state": "idle",
            "holder_pid": sleep_process.pid,
            "holder_starttime": starttime,
            "holder_cmd": cmdline,
            "pi_pid": dead_pid(),
            "pi_starttime": "1",
            "pi_cmd": "sleep 0",
            "generation": 3,
            "sock_path": str(case.run_dir / "missing.sock"),
            "session_file": str(case.base / "x.jsonl"),
            "cwd": str(case.cwd),
            "progress_target": None,
            "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
        }
        (case.run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        assert transport.probe(case.run_dir, "w1") == "unknown"
    finally:
        sleep_process.terminate()
        sleep_process.wait(timeout=5)
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        case2 = make_case(tmp_path, monkeypatch, "r2-probe-chmod")
        transport2 = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
        transport2.spawn(make_launch(case2))
        try:
            sock_path = Path(str(read_meta(case2)["sock_path"]))
            os.chmod(sock_path, 0)
            try:
                assert transport2.probe(case2.run_dir, "w1") == "unknown"
            finally:
                os.chmod(sock_path, 0o600)
        finally:
            transport2.stop(case2.run_dir, "w1")


def test_rpc_pid_reuse_trap_not_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = make_case(tmp_path, monkeypatch, "trap-pid-reuse")
    transport = RpcTransport()
    sleep_process = subprocess.Popen(["sleep", "30"])
    try:
        dead_pi_pid = dead_pid()
        original_identity_of = pi_rpc._identity_of

        def fake_identity_of(pid: int) -> tuple[pi_rpc._PidState, str, str, int]:
            if pid == dead_pi_pid:
                return ("dead", "", "", 0)
            return original_identity_of(pid)

        monkeypatch.setattr(pi_rpc, "_identity_of", fake_identity_of)
        starttime, cmdline = identity_of(sleep_process.pid)
        for name, holder_start, holder_cmd, expected in (
            ("w1", "999999999", cmdline, "dead"),
            (
                "w2",
                starttime,
                "python3 -m hdlib.pi_rpc /elsewhere w2 9 /elsewhere/launch.json",
                "unknown",
            ),
        ):
            meta: dict[str, Any] = {
                "state": "idle",
                "holder_pid": sleep_process.pid,
                "holder_starttime": holder_start,
                "holder_cmd": holder_cmd,
                "pi_pid": dead_pi_pid,
                "pi_starttime": "1",
                "pi_cmd": "sleep 0",
                "generation": 9,
                "sock_path": str(pi_rpc._socket_path(case.run_dir, name)),
                "session_file": str(case.base / f"{name}.jsonl"),
                "cwd": str(case.cwd),
                "progress_target": None,
                "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
            }
            (case.run_dir / f"{name}.meta.json").write_text(json.dumps(meta), encoding="utf-8")
            assert transport.probe(case.run_dir, name) == expected
    finally:
        sleep_process.terminate()
        sleep_process.wait(timeout=5)


def test_rpc_prompt_cancel_peek_ack_and_one_in_flight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r3-cancel")
    write_hook(case, delay=1.5, text="slow done", tool="write")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    transport.spawn(make_launch(case))
    try:
        turn_id = transport.prompt(case.run_dir, "w1", "slow please")
        with pytest.raises(HdError):
            transport.prompt(case.run_dir, "w1", "second")
        handle = transport.wait_handle(case.run_dir, "w1", turn_id)
        results: list[Any] = []

        def wait_in_thread() -> None:
            results.append(handle.wait())

        thread = threading.Thread(target=wait_in_thread)
        thread.start()
        time.sleep(0.15)
        handle.cancel()
        thread.join(timeout=3.0)
        assert not thread.is_alive()
        assert results == [None]
        assert transport.probe(case.run_dir, "w1") == "alive"
        result = transport.wait_handle(case.run_dir, "w1", turn_id).wait(timeout_s=5.0)
        assert result is not None
        assert result.status == "done"
        assert result.text == "slow done"
        assert result.turn_id == turn_id
        assert (case.run_dir / "w1.turn.json").is_file()
        peeked = transport.peek(case.run_dir, "w1", 30)
        assert "slow done" in peeked
        assert "write" in peeked
        transport.ack_turn(case.run_dir, "w1", turn_id)
        assert not (case.run_dir / "w1.turn.json").exists()
        assert transport.status(case.run_dir, "w1").state == "idle"
    finally:
        transport.stop(case.run_dir, "w1")


def test_rpc_late_wait_after_fast_completion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r3-late")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    transport.spawn(make_launch(case))
    try:
        turn_id = transport.prompt(case.run_dir, "w1", "quick")
        time.sleep(0.35)
        result = transport.wait_handle(case.run_dir, "w1", turn_id).wait(timeout_s=3.0)
        assert result is not None
        assert result.status == "done"
        assert result.text == "ok"
        transport.ack_turn(case.run_dir, "w1", turn_id)
    finally:
        transport.stop(case.run_dir, "w1")


CLIENT_PRELUDE = """
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, {skill!r})
from hdlib.pi_rpc import RpcTransport
from hdlib.transport import ProgressSinkSpec, ProgressTarget, TurnResult, WorkerLaunch


def build(config):
    return RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0), WorkerLaunch(
        run_dir=Path(config["run_dir"]),
        name=config["name"],
        cwd=Path(config["cwd"]),
        model="prov/m1",
        thinking=None,
        tools=("read", "write"),
        system_prompts=(),
        extensions=(),
        session_dir=Path(config["session_dir"]),
        resume_session=None,
        extra_env=(),
        progress_target=None,
        progress_sink=ProgressSinkSpec.from_dict(config["progress_sink"]),
    )
"""


def progress_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    for line in path.read_bytes().split(b"\n"):
        if not line.strip():
            continue
        try:
            parsed = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
    return records


def test_rpc_progress_sink_cross_process_cli_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r3-cross")
    write_hook(case, delay=0.4, text="cross done", tool="write")
    log_path = case.base / "progress.jsonl"
    spec = ProgressSinkSpec(kind="file_log", run_root=str(case.base), log_path=str(log_path))
    config = {
        "run_dir": str(case.run_dir),
        "name": "w1",
        "cwd": str(case.cwd),
        "session_dir": str(case.session_dir),
        "progress_sink": spec.to_dict(),
        "turn_out": str(case.base / "turn.txt"),
    }
    config_path = case.base / "client-config.json"
    config_path.write_text(json.dumps(config), encoding="utf-8")
    script_a = (
        CLIENT_PRELUDE.format(skill=str(SKILL))
        + """
config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
transport, launch = build(config)
transport.spawn(launch)
turn_id = transport.prompt(launch.run_dir, launch.name, "cross please")
Path(config["turn_out"]).write_text(str(turn_id), encoding="utf-8")
"""
    )
    script_b = (
        CLIENT_PRELUDE.format(skill=str(SKILL))
        + """
config = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
transport, launch = build(config)
turn_id = int(Path(config["turn_out"]).read_text(encoding="utf-8"))
result = transport.wait_handle(launch.run_dir, launch.name, turn_id).wait(timeout_s=5.0)
peeked = transport.peek(launch.run_dir, launch.name, 30)
if result is not None:
    transport.ack_turn(launch.run_dir, launch.name, result.turn_id)
print(json.dumps({
    "status": None if result is None else result.status,
    "text": "" if result is None else result.text,
    "turn_id": -1 if result is None else result.turn_id,
    "peek_has_text": "cross done" in peeked,
}))
"""
    )
    path_a = case.base / "client_a.py"
    path_b = case.base / "client_b.py"
    path_a.write_text(script_a, encoding="utf-8")
    path_b.write_text(script_b, encoding="utf-8")
    env = dict(os.environ)
    env["FAKE_DIR"] = str(case.fake_dir)
    env["PATH"] = f"{PYFAKE}:{env.get('PATH', os.defpath)}"
    env["PYTHONPATH"] = str(SKILL)
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    try:
        completed_a = subprocess.run(
            [sys.executable, str(path_a), str(config_path)],
            cwd=str(case.cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert completed_a.returncode == 0, completed_a.stderr
        assert (case.base / "turn.txt").is_file()

        def saw_tool_refresh() -> bool:
            for record in progress_records(log_path):
                status = record.get("status")
                if (
                    record.get("event") == "refresh"
                    and isinstance(status, dict)
                    and status.get("state") == "working"
                    and status.get("tool") == "write"
                ):
                    return True
            return False

        wait_until(saw_tool_refresh, "holder tool refresh after CLI A exited", timeout=6.0)
        completed_b = subprocess.run(
            [sys.executable, str(path_b), str(config_path)],
            cwd=str(case.cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert completed_b.returncode == 0, completed_b.stderr
        payload_lines = [line for line in completed_b.stdout.splitlines() if line.strip()]
        payload = json.loads(payload_lines[-1])
        assert payload["status"] == "done"
        assert payload["text"] == "cross done"
        assert payload["peek_has_text"] is True

        def saw_settled_refresh() -> bool:
            for record in progress_records(log_path):
                status = record.get("status")
                if record.get("event") == "clear_worker":
                    return True
                if (
                    record.get("event") == "refresh"
                    and isinstance(status, dict)
                    and status.get("state") == "idle"
                ):
                    return True
            return False

        wait_until(saw_settled_refresh, "settled progress record", timeout=5.0)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


ERROR_CASES: list[tuple[str, list[dict[str, Any]], str, str]] = [
    (
        "a",
        [
            {"type": "extension_error", "error": "boom"},
            assistant("ok ext"),
            {"type": "agent_settled"},
        ],
        "done",
        "ok ext",
    ),
    (
        "b",
        [
            assistant("temporary", stop="error", error="temporary failure"),
            {"type": "agent_end", "willRetry": True},
            {"type": "auto_retry_end", "success": True},
            assistant("left\u2028right"),
            {"type": "agent_settled"},
        ],
        "done",
        "left\u2028right",
    ),
    (
        "c",
        [
            {"type": "response", "command": "prompt", "success": False, "error": "rejected"},
            {"type": "agent_settled"},
        ],
        "local_error",
        "",
    ),
    (
        "d",
        [
            {
                "type": "response",
                "command": "prompt",
                "success": True,
                "data": {"disposition": "handled"},
                "delay_s": 0.5,
            },
            assistant("late"),
            {"type": "agent_settled"},
        ],
        "done",
        "",
    ),
    (
        "e",
        [
            assistant("provider down", stop="error", error="provider down"),
            {"type": "agent_settled"},
        ],
        "provider_error",
        "provider down",
    ),
    (
        "e2",
        [
            {"type": "auto_retry_end", "success": False, "finalError": "still down"},
            {"type": "agent_settled"},
        ],
        "provider_error",
        "",
    ),
    (
        "f",
        [assistant("partial"), {"type": "agent_settled", "aborted": True}],
        "cancelled",
        "partial",
    ),
    (
        "i",
        [
            assistant("429", stop="error", error="429"),
            {"type": "agent_end", "willRetry": True},
            {"type": "agent_settled", "aborted": True},
        ],
        "cancelled",
        "429",
    ),
    (
        "h",
        [
            {"type": "message_start", "message": {"role": "assistant", "content": []}},
            {"crash": True, "exit_code": 1, "stderr": "boom\n"},
            {"type": "agent_settled"},
        ],
        "worker_exited",
        "",
    ),
]


@pytest.mark.parametrize(
    "label,events,expected_status,expected_text",
    ERROR_CASES,
    ids=[case[0] for case in ERROR_CASES],
)
def test_rpc_error_precedence_scripted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    label: str,
    events: list[dict[str, Any]],
    expected_status: str,
    expected_text: str,
) -> None:
    case = make_case(tmp_path, monkeypatch, f"r4-{label}")
    write_fixture(case, events)
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    transport.spawn(make_launch(case))
    try:
        result = run_turn(transport, case, "scripted")
        assert result.status == expected_status
        if expected_text:
            assert result.text == expected_text
        if label == "b":
            assert " distinction" not in result.text
            assert "\u2028" in result.text
        if label == "c":
            assert result.error is not None and "rejected" in result.error
        if label == "e":
            assert result.error is not None and "provider down" in result.error
        if label == "e2":
            assert result.error is not None and "still down" in result.error
        if label == "h":
            assert result.error is not None and "boom" in result.error
        transport.ack_turn(case.run_dir, "w1", result.turn_id)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_blocked_ui_immediate_and_stop_cancels_before_eof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r4-blocked")
    write_fixture(
        case,
        [
            {"type": "extension_ui_request", "id": "u1", "method": "confirm", "title": "Proceed?"},
            {"wait_for_ui_response": True},
            assistant("answered"),
            {"type": "agent_settled"},
        ],
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    transport.spawn(make_launch(case))
    try:
        turn_id = transport.prompt(case.run_dir, "w1", "confirm please")
        blocked = transport.wait_handle(case.run_dir, "w1", turn_id).wait(timeout_s=3.0)
        assert blocked is not None
        assert blocked.status == "blocked_ui"
        assert blocked.blocked_ui is not None
        assert blocked.blocked_ui.id == "u1"
        assert blocked.blocked_ui.method == "confirm"
        status = transport.status(case.run_dir, "w1")
        assert status.state == "blocked_ui" or (
            status.blocked_ui is not None and status.blocked_ui.id == "u1"
        )
        transport.stop(case.run_dir, "w1")
        records = jsonl_records(case.fake_dir / "ui-responses.jsonl")
        assert records == [{"type": "extension_ui_response", "id": "u1", "cancelled": True}]
        assert transport.probe(case.run_dir, "w1") == "dead"
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_timed_dialog_clearance_returns_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r4-timed-dialog")
    write_fixture(
        case,
        [
            {"type": "extension_ui_request", "id": "u1", "method": "select", "title": "Pick"},
            assistant("cleared"),
            {"type": "agent_settled"},
        ],
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    transport.spawn(make_launch(case))
    try:
        turn_id = transport.prompt(case.run_dir, "w1", "pick please")
        result: Any = None
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline:
            result = transport.wait_handle(case.run_dir, "w1", turn_id).wait(timeout_s=0.5)
            if result is not None and result.status == "done":
                break
        assert result is not None
        assert result.status == "done"
        assert result.text == "cleared"
        transport.ack_turn(case.run_dir, "w1", turn_id)
    finally:
        transport.stop(case.run_dir, "w1")


def test_rpc_generation_and_turn_id_monotonic_across_clean_respawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r-monotonic")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    launch = make_launch(case)
    first_status = transport.spawn(launch)
    first_turn = transport.prompt(case.run_dir, "w1", "one")
    first_result = transport.wait_handle(case.run_dir, "w1", first_turn).wait(timeout_s=5.0)
    assert first_result is not None and first_result.status == "done"
    transport.ack_turn(case.run_dir, "w1", first_turn)
    transport.stop(case.run_dir, "w1")
    second_status = transport.spawn(launch)
    try:
        assert second_status.generation == first_status.generation + 1
        second_turn = transport.prompt(case.run_dir, "w1", "two")
        assert second_turn > first_turn
        second_result = transport.wait_handle(case.run_dir, "w1", second_turn).wait(timeout_s=5.0)
        assert second_result is not None
        assert second_result.turn_id == second_turn
        assert second_result.generation == second_status.generation
        peeked = transport.peek(case.run_dir, "w1", 5)
        assert "ok" in peeked
        transport.ack_turn(case.run_dir, "w1", second_turn)
    finally:
        transport.stop(case.run_dir, "w1")


def test_rpc_f1_exec_wrapper_pi_identity_survives_holder_kill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f1-exec")
    wrapper_dir = case.base / "wrapper-bin"
    wrapper_dir.mkdir()
    wrapper = wrapper_dir / "pi"
    wrapper.write_text(f'#!/bin/sh\nexec {PYFAKE / "pi"} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrapper_dir}:{os.environ.get('PATH', os.defpath)}")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    launch = make_launch(case, extra_env=(("FAKE_RPC_IGNORE_EOF", "1"),))
    transport.spawn(launch)
    try:
        meta = read_meta(case)
        old_pi_pid = int(meta["pi_pid"])
        old_generation = int(meta["generation"])
        os.kill(int(meta["holder_pid"]), signal.SIGKILL)
        # Simulate the cmdline recorded before the wrapper exec'd pi:
        # pid/starttime/pgid still match, only the cmdline changed.
        stale = read_meta(case)
        stale["pi_cmd"] = f"{wrapper} --mode rpc --session {stale['session_file']}"
        (case.run_dir / "w1.meta.json").write_text(json.dumps(stale), encoding="utf-8")
        wait_until(
            lambda: transport.probe(case.run_dir, "w1") == "alive",
            "exec'd pi probe alive",
            timeout=5.0,
        )
        status = transport.spawn(launch)
        assert status.generation == old_generation + 1
        wait_until(lambda: _pid_gone(old_pi_pid), "exec'd old pi reaped", timeout=5.0)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_f2_incomplete_meta_unknown_and_never_kills_sleep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f2-incomplete")
    transport = RpcTransport(startup_timeout_s=2.0, stop_timeout_s=0.4)
    (case.run_dir / "w1.meta.json").write_text("{}\n", encoding="utf-8")
    assert transport.probe(case.run_dir, "w1") == "unknown"
    with pytest.raises(HdError):
        transport.spawn(make_launch(case))
    assert (case.run_dir / "w1.meta.json").read_text(encoding="utf-8") == "{}\n"
    sleep_process = subprocess.Popen(["sleep", "30"])
    try:
        _starttime, cmdline = identity_of(sleep_process.pid)
        meta: dict[str, Any] = {
            "state": "idle",
            "generation": 1,
            "holder_pid": dead_pid(),
            "holder_starttime": "1",
            "holder_cmd": "sleep 0",
            "pi_pid": sleep_process.pid,
            "pi_cmd": cmdline,
            "sock_path": str(pi_rpc._socket_path(case.run_dir, "w1")),
            "session_file": str(case.base / "w1.jsonl"),
            "cwd": str(case.cwd),
            "progress_target": None,
            "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
        }
        (case.run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        assert transport.probe(case.run_dir, "w1") == "unknown"
        with pytest.raises(HdError):
            transport.spawn(make_launch(case))
        assert sleep_process.poll() is None
        with pytest.raises(HdError):
            transport.stop(case.run_dir, "w1")
        assert sleep_process.poll() is None
    finally:
        sleep_process.terminate()
        sleep_process.wait(timeout=5)


def test_rpc_f3_sock_path_to_regular_file_is_never_unlinked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f3-sockpath")
    unrelated = case.base / "unrelated.txt"
    unrelated.write_text("keep me\n", encoding="utf-8")
    meta: dict[str, Any] = {
        "state": "idle",
        "generation": 1,
        "holder_pid": dead_pid(),
        "holder_starttime": "1",
        "holder_cmd": "sleep 0",
        "pi_pid": dead_pid(),
        "pi_starttime": "1",
        "pi_cmd": "sleep 0",
        "sock_path": str(unrelated),
        "session_file": str(case.base / "w1.jsonl"),
        "cwd": str(case.cwd),
        "progress_target": None,
        "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
    }
    (case.run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")
    transport = RpcTransport(startup_timeout_s=2.0, stop_timeout_s=0.4)
    with pytest.raises(HdError):
        transport.stop(case.run_dir, "w1")
    assert unrelated.read_text(encoding="utf-8") == "keep me\n"
    assert (case.run_dir / "w1.meta.json").is_file()


def test_rpc_f4_delayed_stop_does_not_kill_replacement_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f4-delayed-stop")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    launch = make_launch(case)
    first = transport.spawn(launch)
    original_request = pi_rpc._request_socket
    paused = threading.Event()
    release = threading.Event()
    seen = {"paused": False}

    def pausing_request(
        sock_path: Path, payload: Mapping[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        if (
            payload.get("op") == "shutdown"
            and payload.get("generation") == first.generation
            and not seen["paused"]
        ):
            seen["paused"] = True
            paused.set()
            release.wait(timeout=15.0)
        return original_request(sock_path, payload, timeout_s)

    monkeypatch.setattr(pi_rpc, "_request_socket", pausing_request)
    delayed = threading.Thread(target=lambda: transport.stop(case.run_dir, "w1"))
    delayed.start()
    try:
        assert paused.wait(timeout=5.0)
        transport.stop(case.run_dir, "w1")
        replacement = transport.spawn(launch)
        assert replacement.generation == first.generation + 1
    finally:
        release.set()
        delayed.join(timeout=10.0)
    assert not delayed.is_alive()
    assert transport.probe(case.run_dir, "w1") == "alive"
    assert transport.status(case.run_dir, "w1").generation == replacement.generation
    with contextlib.suppress(Exception):
        transport.stop(case.run_dir, "w1")


def test_rpc_f5_shared_resume_session_respawn_leaves_other_worker_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f5-shared-session")
    resume = case.base / "shared.jsonl"
    resume.write_text('{"type": "message"}\n', encoding="utf-8")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    extra = (("FAKE_RPC_IGNORE_EOF", "1"),)
    launch_w1 = make_launch(case, "w1", resume_session=resume, extra_env=extra)
    launch_w2 = make_launch(case, "w2", resume_session=resume, extra_env=extra)
    transport.spawn(launch_w1)
    transport.spawn(launch_w2)
    try:
        meta_w1 = read_meta(case, "w1")
        meta_w2 = read_meta(case, "w2")
        w2_pi_pid = int(meta_w2["pi_pid"])
        os.kill(int(meta_w1["holder_pid"]), signal.SIGKILL)
        wait_until(
            lambda: pi_rpc._pid_states_from_meta(meta_w1) == ("dead", "alive"),
            "w1 holder dead, pi alive",
        )
        status = transport.spawn(launch_w1)
        assert status.generation == int(meta_w1["generation"]) + 1
        assert transport.probe(case.run_dir, "w2") == "alive"
        assert not _pid_gone(w2_pi_pid)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w2")


def test_rpc_f6_stop_recovers_pre_publication_holder_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f6-prepub")
    child_pid_path = case.base / "child.pid"
    leader_script = (
        "import os, subprocess, sys, time\n"
        f"child = subprocess.Popen([{str(PYFAKE / 'pi')!r}, '--mode', 'rpc', '--session', "
        f"{str(case.base / 'group-session.jsonl')!r}], stdin=subprocess.PIPE, "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        f"    env={{**os.environ, 'FAKE_DIR': {str(case.fake_dir)!r},\n"
        "        'FAKE_RPC_IGNORE_EOF': '1'})\n"
        f"open({str(child_pid_path)!r}, 'w').write(str(child.pid))\n"
        "time.sleep(3600)\n"
    )
    leader = subprocess.Popen([sys.executable, "-c", leader_script], start_new_session=True)
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    try:
        wait_until(lambda: child_pid_path.is_file(), "group child pid file")
        child_pid = int(child_pid_path.read_text(encoding="utf-8"))
        holder_start, holder_cmd = identity_of(leader.pid)
        meta: dict[str, Any] = {
            "state": "starting",
            "generation": 1,
            "holder_pid": leader.pid,
            "holder_starttime": holder_start,
            "holder_cmd": holder_cmd,
            "holder_pgid": leader.pid,
            "pi_pid": None,
            "pi_starttime": None,
            "pi_cmd": None,
            "pi_pgid": None,
            "sock_path": str(pi_rpc._socket_path(case.run_dir, "w1")),
            "session_file": str(case.base / "group-session.jsonl"),
            "cwd": str(case.cwd),
            "progress_target": None,
            "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
            "stop_timeout_s": 0.5,
        }
        (case.run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        os.kill(leader.pid, signal.SIGKILL)
        leader.wait(timeout=5)
        assert transport.probe(case.run_dir, "w1") == "unknown"
        transport.stop(case.run_dir, "w1")
        wait_until(lambda: _pid_gone(child_pid), "group child terminated", timeout=5.0)
        assert not (case.run_dir / "w1.meta.json").exists()
        assert transport.probe(case.run_dir, "w1") == "dead"
    finally:
        with contextlib.suppress(OSError):
            leader.kill()
        with contextlib.suppress(subprocess.SubprocessError):
            leader.wait(timeout=5)


def test_rpc_f7_stdout_eof_alive_child_is_killed_before_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f7-stdout-eof")
    wrapper_dir = case.base / "eof-bin"
    wrapper_dir.mkdir()
    child_pid_path = case.base / "eof-child.pid"
    script = (
        "#!/usr/bin/env python3\n"
        "import json, os, signal, sys, time\n"
        f"PID_PATH = {str(child_pid_path)!r}\n"
        "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        "line = sys.stdin.buffer.readline()\n"
        "open(PID_PATH, 'w').write(str(os.getpid()))\n"
        "try:\n"
        "    cmd = json.loads(line.decode('utf-8'))\n"
        "except Exception:\n"
        "    cmd = {}\n"
        "sys.stdout.write(json.dumps({'id': cmd.get('id'), 'type': 'response', "
        "'command': 'get_state', 'success': True, 'data': {}}) + '\\n')\n"
        "sys.stdout.flush()\n"
        "os.close(1)\n"
        "time.sleep(3600)\n"
    )
    wrapper = wrapper_dir / "pi"
    wrapper.write_text(script, encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{wrapper_dir}:{os.environ.get('PATH', os.defpath)}")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    transport.spawn(make_launch(case))
    try:
        wait_until(lambda: child_pid_path.is_file(), "eof child pid file")
        child_pid = int(child_pid_path.read_text(encoding="utf-8"))
        meta_path = case.run_dir / "w1.meta.json"
        observed_missing_alive = False
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            if not meta_path.exists():
                observed_missing_alive = observed_missing_alive or not _pid_gone(child_pid)
                break
            time.sleep(0.02)
        assert not observed_missing_alive
        wait_until(lambda: _pid_gone(child_pid), "eof child killed", timeout=8.0)
        wait_until(
            lambda: transport.probe(case.run_dir, "w1") == "dead",
            "probe dead only after child death",
            timeout=8.0,
        )
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_f8_unacked_turns_survive_prompts_stop_and_respawn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f8-unacked")
    write_fixture(
        case,
        [
            {"turn": 1, **assistant("first")},
            {"type": "agent_settled", "turn": 1},
            {"turn": 2, **assistant("second")},
            {"type": "agent_settled", "turn": 2},
        ],
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    launch = make_launch(case)
    transport.spawn(launch)
    first_turn = transport.prompt(case.run_dir, "w1", "one")
    first = transport.wait_handle(case.run_dir, "w1", first_turn).wait(timeout_s=5.0)
    assert first is not None and first.text == "first"
    second_turn = transport.prompt(case.run_dir, "w1", "two")
    second = transport.wait_handle(case.run_dir, "w1", second_turn).wait(timeout_s=5.0)
    assert second is not None and second.text == "second"
    late_first = transport.wait_handle(case.run_dir, "w1", first_turn).wait(timeout_s=3.0)
    assert late_first is not None and late_first.text == "first"
    transport.stop(case.run_dir, "w1")
    assert (case.run_dir / "w1.turn.json").is_file()
    transport.spawn(launch)
    try:
        after_respawn = transport.wait_handle(case.run_dir, "w1", first_turn).wait(timeout_s=3.0)
        assert after_respawn is not None and after_respawn.text == "first"
        transport.ack_turn(case.run_dir, "w1", first_turn)
        assert transport.wait_handle(case.run_dir, "w1", first_turn).wait(timeout_s=0.4) is None
        still_second = transport.wait_handle(case.run_dir, "w1", second_turn).wait(timeout_s=3.0)
        assert still_second is not None and still_second.text == "second"
        transport.ack_turn(case.run_dir, "w1", second_turn)
        assert not (case.run_dir / "w1.turn.json").exists()
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_f10_file_log_sink_without_log_path_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f10-sink")
    transport = RpcTransport(startup_timeout_s=3.0, stop_timeout_s=0.5)
    launch = make_launch(
        case,
        sink=ProgressSinkSpec(kind="file_log", run_root=str(case.base), log_path=None),
    )
    with pytest.raises(HdError):
        transport.spawn(launch)
    assert not (case.run_dir / "w1.meta.json").exists()
    assert not (case.run_dir / "w1.launch.json").exists()
    assert transport.probe(case.run_dir, "w1") == "dead"


def test_rpc_f11_long_name_and_deep_tmpdir_socket_path_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f11-long")
    deep_tmp = case.base / ("d" * 90)
    deep_tmp.mkdir(parents=True)
    monkeypatch.setenv("TMPDIR", str(deep_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)
    name = "w" * 80
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    try:
        status = transport.spawn(make_launch(case, name))
        assert status.liveness == "alive"
        meta = read_meta(case, name)
        sock_path = Path(str(meta["sock_path"]))
        assert len(str(sock_path).encode("utf-8")) <= 96
        assert transport.probe(case.run_dir, name) == "alive"
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, name)


def test_rpc_f12_symlinked_shortened_base_rejected_before_child_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "f12-symlink")
    short_root = Path("/tmp") / f"hd-r12-{os.getpid()}"
    short_run = short_root / "run"
    target = case.base / "symlink-target"
    short_run.mkdir(parents=True, exist_ok=True)
    target.mkdir(parents=True, exist_ok=True)
    link = short_root / "_s"
    with contextlib.suppress(FileExistsError):
        link.symlink_to(target, target_is_directory=True)
    transport = RpcTransport(startup_timeout_s=3.0, stop_timeout_s=0.5)
    launch = replace(make_launch(case, "w" * 80), run_dir=short_run)
    try:
        with pytest.raises(HdError):
            transport.spawn(launch)
        assert list(target.iterdir()) == []
    finally:
        with contextlib.suppress(OSError):
            link.unlink()
        with contextlib.suppress(OSError):
            target.rmdir()
        with contextlib.suppress(OSError):
            short_run.rmdir()
        with contextlib.suppress(OSError):
            short_root.rmdir()


def test_rpc_r1_reused_pgid_leader_is_not_killed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r1-pgid-reuse")
    leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
    transport = RpcTransport(startup_timeout_s=3.0, stop_timeout_s=0.4)
    try:
        wait_until(lambda: os.getpgid(leader.pid) == leader.pid, "sleep is session leader")
        meta: dict[str, Any] = {
            "state": "starting",
            "generation": 1,
            "holder_pid": leader.pid,
            "holder_starttime": "1",
            "holder_cmd": "python3 -m hdlib.pi_rpc /old w1 1 /old/launch.json",
            "holder_pgid": leader.pid,
            "pi_pid": None,
            "pi_starttime": None,
            "pi_cmd": None,
            "pi_pgid": None,
            "sock_path": str(pi_rpc._socket_path(case.run_dir, "w1")),
            "session_file": str(case.base / "w1.jsonl"),
            "cwd": str(case.cwd),
            "progress_target": None,
            "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
            "stop_timeout_s": 0.4,
        }
        (case.run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        with pytest.raises(HdError):
            transport.spawn(make_launch(case))
        assert leader.poll() is None
        with pytest.raises(HdError):
            transport.stop(case.run_dir, "w1")
        assert leader.poll() is None
    finally:
        leader.terminate()
        leader.wait(timeout=5)


def test_rpc_r2_partial_identity_unknown_and_refuses_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r2-partial")
    transport = RpcTransport(startup_timeout_s=3.0, stop_timeout_s=0.4)
    sleep_process = subprocess.Popen(["sleep", "30"])
    try:
        starttime, _cmdline = identity_of(sleep_process.pid)
        meta: dict[str, Any] = {
            "state": "idle",
            "generation": 1,
            "pi_pid": sleep_process.pid,
            "pi_starttime": starttime,
            "sock_path": str(pi_rpc._socket_path(case.run_dir, "w1")),
            "session_file": str(case.base / "w1.jsonl"),
            "cwd": str(case.cwd),
            "progress_target": None,
            "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
        }
        (case.run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")
        assert transport.probe(case.run_dir, "w1") == "unknown"
        with pytest.raises(HdError):
            transport.spawn(make_launch(case))
        assert sleep_process.poll() is None
        with pytest.raises(HdError):
            transport.stop(case.run_dir, "w1")
        assert sleep_process.poll() is None
        both_absent: dict[str, Any] = {
            "state": "idle",
            "generation": 1,
            "sock_path": str(pi_rpc._socket_path(case.run_dir, "w1")),
            "session_file": str(case.base / "w1.jsonl"),
            "cwd": str(case.cwd),
            "progress_target": None,
            "progress_sink": {"kind": "none", "run_root": str(case.base), "log_path": None},
        }
        (case.run_dir / "w1.meta.json").write_text(json.dumps(both_absent), encoding="utf-8")
        assert transport.probe(case.run_dir, "w1") == "unknown"
        with pytest.raises(HdError):
            transport.stop(case.run_dir, "w1")
    finally:
        sleep_process.terminate()
        sleep_process.wait(timeout=5)


def test_rpc_r3_concurrent_ack_and_persist_preserves_new_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r3-ack-race")
    write_fixture(
        case,
        [
            {"turn": 1, **assistant("first")},
            {"type": "agent_settled", "turn": 1},
            {"turn": 2, **assistant("second")},
            {"type": "agent_settled", "turn": 2},
            {"turn": 3, **assistant("third")},
            {"type": "agent_settled", "turn": 3},
        ],
    )
    transport = RpcTransport(startup_timeout_s=15.0, stop_timeout_s=0.5)
    transport.spawn(make_launch(case))
    ack_thread_ref: dict[str, threading.Thread] = {}
    try:
        first_turn = transport.prompt(case.run_dir, "w1", "one")
        first = transport.wait_handle(case.run_dir, "w1", first_turn).wait(timeout_s=15.0)
        assert first is not None and first.text == "first"
        second_turn = transport.prompt(case.run_dir, "w1", "two")
        second = transport.wait_handle(case.run_dir, "w1", second_turn).wait(timeout_s=15.0)
        assert second is not None and second.text == "second"
        original_read = pi_rpc._read_turn_records
        paused = threading.Event()
        release = threading.Event()
        pause_state = {"done": False}

        def pausing_read(run_dir: Path, name: str) -> dict[int, TurnResult]:
            result = original_read(run_dir, name)
            if (
                threading.current_thread() is ack_thread_ref.get("thread")
                and not pause_state["done"]
            ):
                pause_state["done"] = True
                paused.set()
                release.wait(timeout=15.0)
            return result

        monkeypatch.setattr(pi_rpc, "_read_turn_records", pausing_read)
        ack_thread = threading.Thread(
            target=lambda: transport.ack_turn(case.run_dir, "w1", first_turn)
        )
        ack_thread_ref["thread"] = ack_thread
        ack_thread.start()
        third_turn = 0
        try:
            assert paused.wait(timeout=15.0)
            third_turn = transport.prompt(case.run_dir, "w1", "three")

            def saw_third() -> bool:
                log_path = case.run_dir / "w1.rpc.log"
                return log_path.is_file() and "third" in log_path.read_text(
                    encoding="utf-8", errors="replace"
                )

            wait_until(saw_third, "holder received turn 3", timeout=15.0)
            time.sleep(0.5)
        finally:
            release.set()
            ack_thread.join(timeout=15.0)
        assert not ack_thread.is_alive()
        third = transport.wait_handle(case.run_dir, "w1", third_turn).wait(timeout_s=15.0)
        assert third is not None and third.text == "third"
        records = pi_rpc._read_turn_records(case.run_dir, "w1")
        assert set(records) == {second_turn, third_turn}
        transport.ack_turn(case.run_dir, "w1", second_turn)
        transport.ack_turn(case.run_dir, "w1", third_turn)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_r4_holder_waits_for_parent_meta_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r4-meta-race")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    original_verified = pi_rpc._verified_identity

    def delayed_verified(pid: int) -> tuple[str, str, str, int]:
        time.sleep(0.6)
        return original_verified(pid)

    monkeypatch.setattr(pi_rpc, "_verified_identity", delayed_verified)
    try:
        status = transport.spawn(make_launch(case))
        assert status.liveness == "alive"
        assert status.generation == 1
        result = run_turn(transport, case, "go")
        assert result.status == "done"
        transport.ack_turn(case.run_dir, "w1", result.turn_id)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_r5_socket_validation_independent_of_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r5-tmpdir")
    name = "w" * 80
    monkeypatch.setenv("TMPDIR", "/var/tmp")
    monkeypatch.setattr(tempfile, "tempdir", None)
    first_transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    status = first_transport.spawn(make_launch(case, name))
    assert status.liveness == "alive"
    recorded_sock = str(read_meta(case, name)["sock_path"])
    assert len(recorded_sock.encode("utf-8")) <= 96
    monkeypatch.setenv("TMPDIR", "/tmp")
    monkeypatch.setattr(tempfile, "tempdir", None)
    second_transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    try:
        assert second_transport.probe(case.run_dir, name) == "alive"
        turn_id = second_transport.prompt(case.run_dir, name, "hello")
        result = second_transport.wait_handle(case.run_dir, name, turn_id).wait(timeout_s=5.0)
        assert result is not None and result.status == "done"
        second_transport.ack_turn(case.run_dir, name, turn_id)
        second_transport.stop(case.run_dir, name)
        assert second_transport.probe(case.run_dir, name) == "dead"
    finally:
        with contextlib.suppress(Exception):
            second_transport.stop(case.run_dir, name)


def test_rpc_r6_ack_with_transient_socket_failure_invalidates_cached_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r6-ack-cache")
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    transport.spawn(make_launch(case))
    try:
        turn_id = transport.prompt(case.run_dir, "w1", "go")
        result = transport.wait_handle(case.run_dir, "w1", turn_id).wait(timeout_s=5.0)
        assert result is not None and result.status == "done"
        original_request = pi_rpc._request_socket
        failure_state = {"failed": False}

        def flaky_request(
            sock_path: Path, payload: Mapping[str, Any], timeout_s: float
        ) -> dict[str, Any]:
            if payload.get("op") == "ack" and not failure_state["failed"]:
                failure_state["failed"] = True
                raise HdError("transient socket failure")
            return original_request(sock_path, payload, timeout_s)

        monkeypatch.setattr(pi_rpc, "_request_socket", flaky_request)
        transport.ack_turn(case.run_dir, "w1", turn_id)
        assert pi_rpc._read_turn_records(case.run_dir, "w1") == {}
        assert transport.wait_handle(case.run_dir, "w1", turn_id).wait(timeout_s=0.6) is None
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")


def test_rpc_spawn_preserves_builtin_extension_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "r1-builtin-extensions")
    extension = case.base / "ext.ts"
    extension.write_text("", encoding="utf-8")
    launch = make_launch(
        case,
        extensions=(
            Path("builtin:mcp"),
            Path("builtin:tool-search"),
            Path("builtin:codemode"),
            extension,
        ),
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    try:
        status = transport.spawn(launch)
        assert status.liveness == "alive"
        argv = json.loads((agent_dir(case) / "argv.json").read_text(encoding="utf-8"))
        entries = [argv[i + 1] for i, v in enumerate(argv) if v == "-e"]
        assert entries == [
            "builtin:mcp",
            "builtin:tool-search",
            "builtin:codemode",
            str(extension),
        ]
        launch_path = case.run_dir / "w1.launch.json"
        if launch_path.is_file():
            serialized = json.loads(launch_path.read_text(encoding="utf-8"))["launch"]["extensions"]
            assert serialized[:3] == [
                "builtin:mcp",
                "builtin:tool-search",
                "builtin:codemode",
            ]
    finally:
        transport.stop(case.run_dir, "w1")
    assert transport.probe(case.run_dir, "w1") == "dead"


def test_rpc_two_parallel_workers_preserve_sheprd_progress_aggregation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "parallel-sheprd")
    bindir = case.base / "bin"
    bindir.mkdir()
    sheprd_log = case.base / "sheprd.jsonl"
    sheprd_bin = bindir / "sheprd"
    sheprd_bin.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        f"log = Path({str(sheprd_log)!r})\n"
        "with log.open('a', encoding='utf-8') as h:\n"
        "    h.write(json.dumps({'args': sys.argv[1:]}) + '\\n')\n"
        "if len(sys.argv) >= 4 and sys.argv[1:4] == ['progress', 'status', '--json']:\n"
        "    print(json.dumps({'host': 'Local', 'workspace': 'llstack', 'progress': None}))\n",
        encoding="utf-8",
    )
    sheprd_bin.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ.get('PATH', '')}")

    release_w1 = case.base / "release-w1"
    release_w2 = case.base / "release-w2"
    hook = case.fake_dir / "on-rpc-prompt"
    hook.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys, time\n"
        "from pathlib import Path\n"
        "payload = json.loads(sys.stdin.read())\n"
        "prompt = payload.get('prompt', '')\n"
        f"gate = Path({str(release_w1)!r}) if 'one' in prompt else Path({str(release_w2)!r})\n"
        "print(json.dumps({'type': 'tool_execution_start', 'toolName': 'read'}), flush=True)\n"
        "deadline = time.monotonic() + 20.0\n"
        "while not gate.exists() and time.monotonic() < deadline:\n"
        "    time.sleep(0.02)\n"
        "msg = {'role': 'assistant', 'content': [{'type': 'text', 'text': prompt}]}\n"
        "print(json.dumps({'type': 'message_end', 'message': msg}), flush=True)\n"
        "print(json.dumps({'type': 'agent_settled', 'aborted': False}), flush=True)\n",
        encoding="utf-8",
    )
    hook.chmod(0o755)

    def read_sheprd_calls() -> list[list[str]]:
        if not sheprd_log.is_file():
            return []
        return [
            list(json.loads(line)["args"])
            for line in sheprd_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    run_root = case.base / "run-root"
    target = ProgressTarget("HC_TERMINAL_ID", "t2", "sheprd:Local:llstack")
    sink = ProgressSinkSpec(kind="sheprd", run_root=str(run_root))
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=1.0)
    try:
        transport.spawn(replace(make_launch(case, "w1", sink=sink), progress_target=target))
        transport.spawn(replace(make_launch(case, "w2", sink=sink), progress_target=target))
        t1 = transport.prompt(case.run_dir, "w1", "task-one")
        t2 = transport.prompt(case.run_dir, "w2", "task-two")

        def busy_labels_now() -> list[str]:
            return [
                args[3]
                for args in read_sheprd_calls()
                if len(args) >= 4 and args[:3] == ["progress", "busy", "--label"]
            ]

        wait_until(
            lambda: "2× w1:read, w2:read" in busy_labels_now(),
            "parallel compact busy label",
            timeout=15.0,
        )

        release_w1.write_text("go", encoding="utf-8")
        r1 = transport.wait_handle(case.run_dir, "w1", t1).wait(timeout_s=5.0)
        assert r1 is not None and r1.status == "done"
        transport.ack_turn(case.run_dir, "w1", t1)

        wait_until(
            lambda: bool(busy_labels_now()) and busy_labels_now()[-1] == "w2 · read",
            "w2 only busy after w1 done",
            timeout=15.0,
        )
        mid_calls = read_sheprd_calls()
        progress_actions = [
            args[1]
            for args in mid_calls
            if len(args) >= 2 and args[0] == "progress" and args[1] in ("busy", "clear")
        ]
        assert progress_actions[-1] == "busy", f"expected busy while w2 runs, got {mid_calls}"
        busy_after_w1 = busy_labels_now()
        assert busy_after_w1[-1] == "w2 · read"

        release_w2.write_text("go", encoding="utf-8")
        r2 = transport.wait_handle(case.run_dir, "w2", t2).wait(timeout_s=5.0)
        assert r2 is not None and r2.status == "done"
        transport.ack_turn(case.run_dir, "w2", t2)

        def saw_w2_done() -> bool:
            progress_calls = [
                args for args in read_sheprd_calls() if len(args) >= 2 and args[0] == "progress"
            ]
            return bool(progress_calls) and progress_calls[-1] == [
                "progress",
                "done",
                "--label",
                "w2 · ok",
            ]

        wait_until(saw_w2_done, "w2 done progress", timeout=15.0)
        final_progress = [
            args for args in read_sheprd_calls() if len(args) >= 2 and args[0] == "progress"
        ]
        assert final_progress[-1] == ["progress", "done", "--label", "w2 · ok"]
        final_actions = [args[1] for args in final_progress if args[1] in ("busy", "clear")]
        assert final_actions[-1] == "busy"
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w2")


def test_rpc_log_skips_deltas_summarizes_end_events_and_truncates_large_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "rpc-log-compact")
    big_blob = "A" * 20000
    full_reply = "reply-start-" + ("B" * 6000) + "-reply-end"
    write_fixture(
        case,
        [
            {
                "turn": 1,
                "type": "message_start",
                "message": {"role": "assistant", "blob": big_blob},
            },
            {
                "turn": 1,
                "type": "message_update",
                "assistantMessageEvent": {"type": "toolcall_delta", "delta": "x" * 1000},
            },
            {"turn": 1, "type": "tool_execution_update", "partialResult": {"blob": big_blob}},
            {
                "turn": 1,
                "type": "tool_execution_end",
                "toolName": "read",
                "result": {"content": [{"type": "image", "data": big_blob}]},
            },
            {
                "turn": 1,
                "type": "turn_end",
                "message": {"role": "assistant", "blob": big_blob},
                "toolResults": [{"blob": big_blob}],
            },
            {"turn": 1, **assistant(full_reply)},
            {
                "turn": 1,
                "type": "agent_end",
                "willRetry": False,
                "messages": [{"role": "assistant", "blob": big_blob}] * 3,
            },
            {"turn": 1, "type": "agent_settled"},
        ],
    )
    transport = RpcTransport(startup_timeout_s=5.0, stop_timeout_s=0.5)
    try:
        transport.spawn(make_launch(case))
        result = run_turn(transport, case, "go")
        assert result.status == "done"
        assert result.text == full_reply
        transport.ack_turn(case.run_dir, "w1", result.turn_id)

        log_text = (case.run_dir / "w1.rpc.log").read_text(encoding="utf-8")
        lines = [line for line in log_text.splitlines() if line]
        assert not any('"message_update"' in line for line in lines)
        assert not any('"tool_execution_update"' in line for line in lines)
        assert not any('"message_start"' in line for line in lines)
        assert any(
            '"type": "agent_end"' in line and '"messages_count": 3' in line for line in lines
        )
        assert any(
            '"type": "turn_end"' in line and '"tool_results_count": 1' in line for line in lines
        )
        assert any("tool_execution_end" in line and "[truncated " in line for line in lines)
        assert any("reply-start-" in line and "[truncated " in line for line in lines)
        assert all(len(line.encode("utf-8")) <= pi_rpc.RPC_LOG_LINE_LIMIT + 64 for line in lines)
    finally:
        with contextlib.suppress(Exception):
            transport.stop(case.run_dir, "w1")

    non_json_utf8 = ("Ж" * 3000).encode("utf-8")
    formatted = pi_rpc._format_rpc_log_line(non_json_utf8, None)
    assert formatted is not None
    decoded = formatted.decode("utf-8")
    assert "[truncated " in decoded
    assert len(formatted) <= pi_rpc.RPC_LOG_LINE_LIMIT + 64


def test_rpc_peek_reads_only_log_tail_for_large_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = make_case(tmp_path, monkeypatch, "peek-tail")
    log_path = case.run_dir / "w1.rpc.log"
    prefix_line = "early-" + ("X" * 1000) + "\n"
    tail_lines = [f"tail-line-{idx}" for idx in range(5)]
    log_path.write_text(
        prefix_line * 120 + "\n".join(tail_lines) + "\n",
        encoding="utf-8",
    )
    assert log_path.stat().st_size > pi_rpc.PEEK_LOG_TAIL_BYTES

    transport = RpcTransport()
    peeked = transport.peek(case.run_dir, "w1", 3)
    assert peeked == "\n".join(tail_lines[-3:])

    single_huge_line = "H" * (pi_rpc.PEEK_LOG_TAIL_BYTES + 2048) + "END-MARKER\n"
    log_path.write_text(single_huge_line, encoding="utf-8")
    peeked_huge = transport.peek(case.run_dir, "w1", 2)
    assert peeked_huge.endswith("END-MARKER")
    assert len(peeked_huge.encode("utf-8")) <= pi_rpc.PEEK_LOG_TAIL_BYTES


class _OpPromptFakeStdin:
    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        return None


class _OpPromptFakePi:
    def __init__(self) -> None:
        self.stdin = _OpPromptFakeStdin()
        self.pid = 424242

    def poll(self) -> int | None:
        return None


class _OpPromptBlockingSink:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls: list[str] = []

    def _wait(self, label: str) -> None:
        self.started.set()
        self.release.wait(timeout=10.0)
        self.calls.append(label)

    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        self._wait("refresh")

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None:
        self._wait("clear")

    def finish_worker(
        self, target: ProgressTarget | None, run_dir: Path, name: str, outcome: str
    ) -> None:
        self._wait(f"finish:{outcome}")


def _make_op_prompt_holder(run_dir: Path) -> tuple[pi_rpc._Holder, _OpPromptBlockingSink]:
    run_dir.mkdir(parents=True, exist_ok=True)
    sink = _OpPromptBlockingSink()
    holder = pi_rpc._Holder(run_dir, "w1", 1, run_dir / "launch.json")
    holder._meta = {"generation": 1, "next_turn_id": 1, "state": "idle"}
    holder._ready = True
    holder._pi = cast(Any, _OpPromptFakePi())
    holder._sink = cast(Any, sink)
    holder._schedule_sink_refresh(holder._status_snapshot(state="starting"))
    assert sink.started.wait(timeout=2.0)
    return holder, sink


def test_holder_op_prompt_returns_before_blocked_settle_persist_releases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, sink = _make_op_prompt_holder(tmp_path / "run")
    release_persist = threading.Event()
    persist_started = threading.Event()
    settle_ref: dict[str, threading.Thread] = {}
    original_persist = pi_rpc._persist_turn_result

    def blocking_persist(
        persist_run_dir: Path, name: str, result: TurnResult, request_id: str | None = None
    ) -> None:
        persist_started.set()
        release_persist.wait(timeout=10.0)
        original_persist(persist_run_dir, name, result, request_id)

    monkeypatch.setattr(pi_rpc, "_persist_turn_result", blocking_persist)

    def fake_send(payload: Mapping[str, Any]) -> None:
        settle_thread = threading.Thread(
            target=lambda: holder._on_pi_event({"type": "agent_settled"}), daemon=True
        )
        settle_ref["thread"] = settle_thread
        settle_thread.start()
        persist_started.wait(timeout=5.0)

    monkeypatch.setattr(holder, "_send_pi", fake_send)
    responses: list[dict[str, Any]] = []
    prompt_thread = threading.Thread(
        target=lambda: responses.append(holder._op_prompt("go")), daemon=True
    )
    prompt_finished_before_release = False
    prompt_elapsed = 0.0
    sink_pending_after_settle: tuple[str, Any] | None = None
    try:
        started = time.monotonic()
        prompt_thread.start()
        prompt_thread.join(timeout=1.5)
        prompt_elapsed = time.monotonic() - started
        prompt_finished_before_release = not prompt_thread.is_alive()
    finally:
        release_persist.set()
        prompt_thread.join(timeout=5.0)
        settle_thread = settle_ref.get("thread")
        if settle_thread is not None:
            settle_thread.join(timeout=5.0)
        sink_pending_after_settle = holder._sink_pending
        sink.release.set()
        holder._stop_sink_thread()
    assert prompt_finished_before_release
    assert prompt_elapsed < 1.5
    assert responses == [{"ok": True, "turn_id": 1}]
    settle_thread = settle_ref.get("thread")
    assert settle_thread is not None
    assert not settle_thread.is_alive()
    assert holder._current_turn_id is None
    assert sink_pending_after_settle == ("finish", ("done", 1))


def test_holder_op_prompt_stale_refresh_does_not_overwrite_finish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, sink = _make_op_prompt_holder(tmp_path / "run")

    def fake_send(payload: Mapping[str, Any]) -> None:
        holder._on_pi_event({"type": "agent_settled"})

    monkeypatch.setattr(holder, "_send_pi", fake_send)
    try:
        response = holder._op_prompt("go")
        assert response == {"ok": True, "turn_id": 1}
        assert holder._sink_pending == ("finish", ("done", 1))
        assert holder._current_turn_id is None
    finally:
        sink.release.set()
        holder._stop_sink_thread()


def test_holder_counts_compaction_and_retry_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, sink = _make_op_prompt_holder(tmp_path / "run")
    holder._compaction_starts = 9
    holder._auto_retries = 9

    def fake_send(payload: Mapping[str, Any]) -> None:
        return None

    monkeypatch.setattr(holder, "_send_pi", fake_send)
    try:
        assert holder._op_prompt("go") == {"ok": True, "turn_id": 1}
        assert holder._compaction_starts == 0
        assert holder._auto_retries == 0
        for event in (
            {"type": "auto_compaction_start"},
            {"type": "auto_compaction_end", "errorMessage": "oom"},
            {"type": "compaction_start"},
            {"type": "compaction_end"},
            {"type": "auto_retry_end", "success": True},
            {"type": "auto_retry_end", "success": False, "finalError": "boom"},
        ):
            holder._on_pi_event(event)
        with holder._cond:
            result = holder._finish_turn_locked("done", "ok", None)
        assert result is not None
        assert result.compaction_starts == 2
        assert result.compaction_ends == 2
        assert result.compaction_errors == 1
        assert result.auto_retries == 2
        payload = pi_rpc._turn_to_dict(result)
        assert payload["compaction_starts"] == 2
        assert payload["compaction_ends"] == 2
        assert payload["compaction_errors"] == 1
        assert payload["auto_retries"] == 2
        assert pi_rpc._turn_from_dict(payload) == result
    finally:
        sink.release.set()
        holder._stop_sink_thread()


def test_turn_from_dict_defaults_counters_for_legacy_records() -> None:
    legacy = pi_rpc._turn_from_dict(
        {
            "turn_id": 7,
            "generation": 1,
            "status": "done",
            "text": "ok",
            "error": None,
            "ctx": "",
            "blocked_ui": None,
            "session_file": None,
            "ended_ts": 123,
        }
    )
    assert legacy.compaction_starts == 0
    assert legacy.compaction_ends == 0
    assert legacy.compaction_errors == 0
    assert legacy.auto_retries == 0
