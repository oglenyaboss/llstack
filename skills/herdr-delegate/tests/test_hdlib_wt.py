from __future__ import annotations

import contextlib
import json
import subprocess
from pathlib import Path
from typing import cast

import hdlib.wt as wt
import pytest
from conftest import FakeTransport
from hdlib.errors import HdError


def test_probe_delegates_to_transport_tri_state(tmp_path: Path) -> None:
    transport = FakeTransport()
    for value in ("alive", "dead", "unknown"):
        transport.set_probe("w1", value)
        assert wt._probe(tmp_path, "w1", transport) == value


def test_entry_lock_is_nonblocking(tmp_path: Path) -> None:
    first = wt.entry_lock(tmp_path, "feat-a")
    second = wt.entry_lock(tmp_path, "feat-a")
    first.acquire()
    try:
        with pytest.raises(HdError, match="busy"):
            second.acquire()
    finally:
        first.release()
    second.acquire()
    second.release()


def test_setup_timeout_kills_hook_group(
    hd_env: object, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from conftest import HdEnv

    assert isinstance(hd_env, HdEnv)
    hook = hd_env.repo / ".llstack" / "wt-setup"
    hook.parent.mkdir()
    marker = hd_env.root / "child"
    hook.write_text(f"#!/bin/sh\nsleep 300 &\necho $! > '{marker}'\nwait\n")
    hook.chmod(0o755)
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
        ).returncode
        == 0
    )
    monkeypatch.chdir(hd_env.repo)
    monkeypatch.setattr(wt, "HOOK_TIMEOUT_S", 0.3)
    with pytest.raises(HdError, match="timed out"):
        wt.cmd_create("feat-a", base=None, branch=None, path=str(hd_env.root / "target"))
    entry = wt.load_entry(hd_env.repo / ".git", "feat-a")
    assert entry is not None and entry["status"] == "setup_failed"
    assert "hook_pgid" not in entry
    pid = int(marker.read_text())
    info = wt._process_info(pid)
    assert info is None or info[0] == "Z"


def test_worktree_env_managed_only(hd_env: object, monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import HdEnv

    assert isinstance(hd_env, HdEnv)
    assert wt.worktree_env(hd_env.repo) == {}
    assert wt.worktree_env(hd_env.root) == {}
    monkeypatch.chdir(hd_env.repo)
    path = wt.cmd_create("feat-a", base=None, branch=None, path=str(hd_env.root / "target"))
    assert wt.worktree_env(path) == {
        "HD_MAIN_ROOT": str(hd_env.repo.resolve()),
        "HD_WORKTREE_PATH": path,
        "HD_WORKTREE_NAME": "feat-a",
        "HD_WORKTREE_BRANCH": "feat-a",
        "HD_WORKTREE_SLOT": "1",
    }
    assert hd_env.git("checkout", "--detach", cwd=Path(path)).returncode == 0
    assert wt.worktree_env(path)["HD_WORKTREE_BRANCH"] == ""


def test_portable_orphan_identity_and_recovery(
    hd_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os
    import signal
    import sys
    import time

    from conftest import HdEnv

    assert isinstance(hd_env, HdEnv)
    hook = hd_env.repo / ".llstack" / "wt-setup"
    hook.parent.mkdir()
    started = hd_env.root / "started"
    hook.write_text(f"#!/bin/sh\nsleep 300 &\necho started > '{started}'\nwait\n")
    hook.chmod(0o755)
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
        ).returncode
        == 0
    )
    environment = hd_env.child_env()
    environment["PYTHONPATH"] = str(Path(wt.__file__).resolve().parent.parent)
    supervisor = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import hdlib.wt as w; w._proc_available=lambda: False; "
            "w.cmd_create('feat-a', base=None, branch=None, path=None)",
        ],
        cwd=hd_env.repo,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    metadata = hd_env.repo / ".git" / "hd-wt" / "feat-a.json"
    entry: dict[str, object] = {}
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if metadata.exists():
                entry = json.loads(metadata.read_text())
                if started.exists() and entry.get("hook_identity"):
                    break
            time.sleep(0.02)
        assert started.exists() and entry.get("hook_identity")
        supervisor.kill()
        supervisor.wait(timeout=5)
        monkeypatch.setattr(wt, "_proc_available", lambda: False)
        monkeypatch.chdir(hd_env.repo)
        pgid = int(cast(int, entry["hook_pgid"]))
        altered = dict(entry, hook_identity=["ps", "wrong"])
        with pytest.raises(HdError, match="cannot safely identify"):
            wt.recover_hook(hd_env.repo / ".git", altered, terminate=True)
        assert wt._group_alive(pgid)
        wt.recover_hook(hd_env.repo / ".git", entry, terminate=True)
        assert not wt._group_alive(pgid)
        entry = {}
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait()
        if entry.get("hook_pgid"):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(cast(int, entry["hook_pgid"]), signal.SIGKILL)


def test_force_teardown_refuses_unconfirmed_group_cleanup(
    hd_env: object, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from conftest import HdEnv

    assert isinstance(hd_env, HdEnv)
    hook = hd_env.repo / ".llstack" / "wt-teardown"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\nsleep 300 &\nwait\n")
    hook.chmod(0o755)
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
        ).returncode
        == 0
    )
    monkeypatch.chdir(hd_env.repo)
    path = wt.cmd_create("feat-a", base=None, branch=None, path=str(hd_env.root / "target"))
    monkeypatch.setattr(wt, "HOOK_TIMEOUT_S", 0.2)

    def fail_wait(pgid: int) -> None:
        raise HdError("hook process group did not terminate")

    monkeypatch.setattr(wt, "_wait_group", fail_wait)
    with pytest.raises(HdError, match="did not terminate"):
        wt.cmd_rm("feat-a", force=True, delete_branch=False, transport=FakeTransport())
    entry = wt.load_entry(hd_env.repo / ".git", "feat-a")
    assert entry is not None and entry.get("hook_pgid")
    assert Path(path).exists()


def test_portable_missing_or_malformed_identity_refuses_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    process = subprocess.Popen(["sleep", "300"], start_new_session=True)
    try:
        monkeypatch.setattr(wt, "_proc_available", lambda: False)
        entry = {"name": "feat-a", "hook_pgid": process.pid, "hook_identity": ["ps", "wrong"]}
        for output in (None, "", "bad date", "Mon Foo 99 99:99:99 2025"):
            monkeypatch.setattr(wt, "_ps", lambda *args, value=output: value)
            with pytest.raises(HdError, match="cannot safely identify"):
                wt.recover_hook(tmp_path, entry, terminate=True)
            assert process.poll() is None
    finally:
        process.kill()
        process.wait()


def test_portable_hook_does_not_start_without_identity(
    hd_env: object, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from conftest import HdEnv

    assert isinstance(hd_env, HdEnv)
    hook = hd_env.repo / ".llstack" / "wt-setup"
    hook.parent.mkdir()
    marker = hd_env.root / "started"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    hook.chmod(0o755)
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
        ).returncode
        == 0
    )
    monkeypatch.chdir(hd_env.repo)
    monkeypatch.setattr(wt, "_proc_available", lambda: False)
    monkeypatch.setattr(wt, "_ps", lambda *args: None)
    with pytest.raises(HdError, match="cannot safely identify"):
        wt.cmd_create("feat-a", base=None, branch=None, path=str(hd_env.root / "target"))
    assert not marker.exists()
    entry = wt.load_entry(hd_env.repo / ".git", "feat-a")
    assert entry is not None and entry["status"] == "setup_failed"


def test_force_teardown_timeout_after_cleanup_continues(
    hd_env: object, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    from conftest import HdEnv

    assert isinstance(hd_env, HdEnv)
    hook = hd_env.repo / ".llstack" / "wt-teardown"
    hook.parent.mkdir()
    hook.write_text("#!/bin/sh\nsleep 300 &\nwait\n")
    hook.chmod(0o755)
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
        ).returncode
        == 0
    )
    monkeypatch.chdir(hd_env.repo)
    path = wt.cmd_create("feat-a", base=None, branch=None, path=str(hd_env.root / "target"))
    monkeypatch.setattr(wt, "HOOK_TIMEOUT_S", 0.2)
    assert wt.cmd_rm("feat-a", force=True, delete_branch=False, transport=FakeTransport()) == ""
    assert not Path(path).exists()
    assert "WARNING" in capfd.readouterr().err
