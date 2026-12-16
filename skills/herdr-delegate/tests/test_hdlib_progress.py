from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib import locks, progress, transport
from hdlib.locks import FileLock
from hdlib.progress import SheprdProgressSink

FAKE_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

LOG = Path(__LOG__)
CONFIG = Path(__CONFIG__)


def counter(action):
    path = LOG.with_name(LOG.name + ".count-" + action)
    try:
        value = int(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        value = 0
    value += 1
    path.write_text(str(value), encoding="utf-8")
    return value


def main():
    try:
        config = json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        config = {}
    marker = config.get("sigterm_marker")
    if marker:
        def _on_sigterm(signum, frame):
            Path(str(marker)).write_text("term", encoding="utf-8")
            sys.exit(0)
        signal.signal(signal.SIGTERM, _on_sigterm)
    if config.get("sigterm_ignore"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    args = sys.argv[1:]
    record = {"args": args, "env": dict(os.environ)}
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")
    action = args[1] if len(args) > 1 and args[0] == "progress" else ""
    if action:
        count = counter(action)
        detach_s = float(config.get("detach_sleep_s", 0.0) or 0.0)
        detach_calls = int(config.get("detach_sleep_calls", 0) or 0)
        if count <= detach_calls and detach_s > 0:
            subprocess.Popen(["setsid", "sleep", str(detach_s)])
        sleep_s = float(config.get(action + "_sleep_s", 0.0) or 0.0)
        sleep_calls = int(config.get(action + "_sleep_calls", 0) or 0)
        if count <= sleep_calls and sleep_s > 0:
            time.sleep(sleep_s)
    if action == "status":
        status_exit = int(config.get("status_exit", 0) or 0)
        if status_exit:
            return status_exit
        if "status_stdout" in config:
            sys.stdout.write(str(config["status_stdout"]) + "\n")
            return 0
        selector = ""
        for var in ("HC_TERMINAL_ID", "HERDR_WORKSPACE_ID"):
            if os.environ.get(var):
                selector = var + "=" + os.environ[var]
                break
        entry = config.get("status_by_selector", {}).get(selector)
        if entry is None:
            return 5
        payload = {"host": entry["host"], "workspace": entry["workspace"], "progress": None}
        sys.stdout.write(json.dumps(payload) + "\n")
        return 0
    codes = config.get("exit_codes") or {}
    if action and isinstance(codes.get(action), list):
        scheduled = codes[action]
        if count <= len(scheduled):
            return int(scheduled[count - 1] or 0)
    return int(config.get("exit_code", 0) or 0)


if __name__ == "__main__":
    sys.exit(main())
"""


def default_config() -> dict[str, Any]:
    return {
        "status_by_selector": {
            "HC_TERMINAL_ID=t2": {"host": "Local", "workspace": "llstack"},
            "HERDR_WORKSPACE_ID=wD": {"host": "Local", "workspace": "llstack"},
            "HERDR_WORKSPACE_ID=w9": {"host": "Work PC", "workspace": "other"},
        },
        "status_exit": 0,
        "exit_code": 0,
        "exit_codes": {},
        "status_stdout": None,
        "busy_sleep_s": 0.0,
        "busy_sleep_calls": 0,
        "clear_sleep_s": 0.0,
        "clear_sleep_calls": 0,
        "status_sleep_s": 0.0,
        "status_sleep_calls": 0,
        "detach_sleep_s": 0.0,
        "detach_sleep_calls": 0,
        "sigterm_marker": None,
        "sigterm_ignore": False,
    }


class FakeSheprd:
    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.bindir = root / "bin"
        self.bindir.mkdir(parents=True, exist_ok=True)
        self.log = root / "calls.jsonl"
        self.config_path = root / "sheprd-config.json"
        script = FAKE_SCRIPT.replace("__LOG__", repr(str(self.log))).replace(
            "__CONFIG__", repr(str(self.config_path))
        )
        executable = self.bindir / "sheprd"
        executable.write_text(script, encoding="utf-8")
        executable.chmod(0o755)
        self.set_config()
        original_path = os.environ.get("PATH", "")
        monkeypatch.setenv("PATH", f"{self.bindir}:{original_path}")

    def set_config(self, **overrides: Any) -> None:
        config = default_config()
        config.update(overrides)
        if config.get("status_stdout") is None:
            config.pop("status_stdout", None)
        self.config_path.write_text(json.dumps(config), encoding="utf-8")

    def clear_calls(self) -> None:
        self.log.unlink(missing_ok=True)
        for counter_path in self.log.parent.glob(self.log.name + ".count-*"):
            counter_path.unlink(missing_ok=True)

    def calls(self) -> list[dict[str, Any]]:
        if not self.log.is_file():
            return []
        calls: list[dict[str, Any]] = []
        for line in self.log.read_text(encoding="utf-8").splitlines():
            if line.strip():
                parsed: Any = json.loads(line)
                assert isinstance(parsed, dict)
                calls.append(cast(dict[str, Any], parsed))
        return calls


@pytest.fixture
def fake_sheprd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> FakeSheprd:
    return FakeSheprd(tmp_path / "fake-sheprd", monkeypatch)


def install_remote_shim(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    home = tmp_path / "remote-home"
    shim = home / ".local/state/herdr/gpui/bin/herdr-gpui"
    shim.parent.mkdir(parents=True)
    shutil.copy2(fake_sheprd.bindir / "sheprd", shim)
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    (empty / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(home))
    return shim


TARGET_A = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "sheprd:Local:llstack")
TARGET_B = transport.ProgressTarget("HERDR_WORKSPACE_ID", "wD", "sheprd:Local:llstack")
TARGET_C = transport.ProgressTarget("HERDR_WORKSPACE_ID", "w9", "sheprd:Work PC:other")


def alive_probe(run_dir: Path, name: str) -> transport.Liveness:
    return "alive"


def make_status(
    name: str = "w1",
    state: transport.WorkerState = "working",
    tool: str | None = "bash",
) -> transport.WorkerStatus:
    return transport.WorkerStatus(
        name=name,
        liveness="alive",
        state=state,
        tool=tool,
        ctx="ctx",
        session_file=None,
        generation=1,
        blocked_ui=None,
    )


def make_sink(
    run_root: Path,
    probe_fn: Callable[[Path, str], transport.Liveness] = alive_probe,
    timeout_s: float = 1.0,
) -> SheprdProgressSink:
    return SheprdProgressSink(run_root, probe_fn=probe_fn, timeout_s=timeout_s)


def call_args(call: dict[str, Any]) -> list[str]:
    args = call.get("args")
    assert isinstance(args, list)
    return [str(item) for item in args]


def call_env(call: dict[str, Any]) -> dict[str, str]:
    env = call.get("env")
    assert isinstance(env, dict)
    return {str(key): str(value) for key, value in env.items()}


def workspace_of_call(call: dict[str, Any]) -> str:
    env = call_env(call)
    if env.get("HC_TERMINAL_ID") == "t2" or env.get("HERDR_WORKSPACE_ID") == "wD":
        return "llstack"
    if env.get("HERDR_WORKSPACE_ID") == "w9":
        return "other"
    return "unknown"


def actions_for(calls: list[dict[str, Any]], workspace: str) -> list[str]:
    actions: list[str] = []
    for call in calls:
        args = call_args(call)
        if (
            len(args) >= 2
            and args[0] == "progress"
            and args[1] in ("busy", "clear")
            and workspace_of_call(call) == workspace
        ):
            actions.append(args[1])
    return actions


def progress_argv(calls: list[dict[str, Any]]) -> list[list[str]]:
    argv: list[list[str]] = []
    for call in calls:
        args = call_args(call)
        if len(args) >= 2 and args[0] == "progress" and args[1] != "status":
            argv.append(args)
    return argv


def busy_labels(calls: list[dict[str, Any]], workspace: str) -> list[str]:
    labels: list[str] = []
    for call in calls:
        args = call_args(call)
        if (
            len(args) >= 4
            and args[:3] == ["progress", "busy", "--label"]
            and workspace_of_call(call) == workspace
        ):
            labels.append(args[3])
    return labels


def state_payloads(run_root: Path) -> list[dict[str, Any]]:
    progress_root = run_root / "_progress"
    if not progress_root.is_dir():
        return []
    payloads: list[dict[str, Any]] = []
    for path in sorted(progress_root.rglob("state.json")):
        parsed: Any = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)
        payloads.append(cast(dict[str, Any], parsed))
    return payloads


def state_for_workspace(run_root: Path, workspace_key: str) -> dict[str, Any]:
    for payload in state_payloads(run_root):
        if payload.get("workspace_key") == workspace_key:
            return payload
    raise AssertionError(f"no state for {workspace_key}")


def workers_of(payload: dict[str, Any]) -> dict[str, Any]:
    workers = payload.get("workers")
    assert isinstance(workers, dict)
    return cast(dict[str, Any], workers)


def test_resolve_prioritizes_hc_terminal_id(fake_sheprd: FakeSheprd) -> None:
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2", "HERDR_WORKSPACE_ID": "wD"})
    assert target == TARGET_A
    calls = fake_sheprd.calls()
    assert len(calls) == 1
    assert call_args(calls[0]) == ["progress", "status", "--json"]
    env = call_env(calls[0])
    assert env["HC_TERMINAL_ID"] == "t2"
    assert "HERDR_WORKSPACE_ID" not in env
    assert "PATH" in env
    assert set(env) <= {
        "PATH",
        "HOME",
        "USER",
        "XDG_RUNTIME_DIR",
        "TMPDIR",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
        "HC_TERMINAL_ID",
    }


def test_resolve_herdr_selector_yields_same_workspace_key(fake_sheprd: FakeSheprd) -> None:
    target = progress.resolve_progress_target({"HERDR_WORKSPACE_ID": "wD"})
    assert target == TARGET_B
    assert target is not None
    assert target.workspace_key == TARGET_A.workspace_key
    calls = fake_sheprd.calls()
    assert len(calls) == 1
    env = call_env(calls[0])
    assert env["HERDR_WORKSPACE_ID"] == "wD"
    assert "HC_TERMINAL_ID" not in env


def test_resolve_empty_hc_falls_back_to_herdr_other_workspace(
    fake_sheprd: FakeSheprd,
) -> None:
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "", "HERDR_WORKSPACE_ID": "w9"})
    assert target == TARGET_C


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"HC_TERMINAL_ID": ""},
        {"HERDR_WORKSPACE_ID": ""},
        {"HC_TERMINAL_ID": "", "HERDR_WORKSPACE_ID": ""},
    ],
)
def test_resolve_returns_none_without_selector(
    fake_sheprd: FakeSheprd, env: dict[str, str]
) -> None:
    assert progress.resolve_progress_target(env) is None
    assert fake_sheprd.calls() == []


def test_resolve_falls_back_when_sheprd_exits_nonzero(fake_sheprd: FakeSheprd) -> None:
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "unknown-t"})
    assert target == transport.ProgressTarget(
        "HC_TERMINAL_ID", "unknown-t", "selector:HC_TERMINAL_ID:unknown-t"
    )


def test_resolve_falls_back_when_sheprd_missing(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"})
    assert target == transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")


def test_resolve_uses_managed_shim_when_sheprd_missing(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_remote_shim(fake_sheprd, tmp_path, monkeypatch)
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"})
    assert target == TARGET_A
    calls = fake_sheprd.calls()
    assert len(calls) == 1
    assert call_args(calls[0]) == ["progress", "status", "--json"]


def test_refresh_uses_managed_shim_when_sheprd_missing(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_remote_shim(fake_sheprd, tmp_path, monkeypatch)
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    calls = fake_sheprd.calls()
    assert actions_for(calls, "llstack") == ["busy"]
    assert call_env(calls[0])["HC_TERMINAL_ID"] == "t2"


@pytest.mark.parametrize(
    "status_stdout",
    [
        "not json{",
        json.dumps({"host": "", "workspace": "llstack", "progress": None}),
        json.dumps({"host": "Local", "progress": None}),
        json.dumps(["Local", "llstack"]),
    ],
)
def test_resolve_falls_back_on_invalid_status_output(
    fake_sheprd: FakeSheprd, status_stdout: str
) -> None:
    fake_sheprd.set_config(status_stdout=status_stdout)
    target = progress.resolve_progress_target({"HERDR_WORKSPACE_ID": "wD"})
    assert target == transport.ProgressTarget(
        "HERDR_WORKSPACE_ID", "wD", "selector:HERDR_WORKSPACE_ID:wD"
    )


def test_resolve_falls_back_on_timeout_without_raising(fake_sheprd: FakeSheprd) -> None:
    fake_sheprd.set_config(status_sleep_s=5.0, status_sleep_calls=1)
    started = time.monotonic()
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, timeout_s=0.3)
    assert time.monotonic() - started < 2.0
    assert target == transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")


def test_create_sink_returns_sheprd_sink(tmp_path: Path) -> None:
    spec = transport.ProgressSinkSpec(kind="sheprd", run_root=str(tmp_path / "run-root"))
    sink = progress.create_sink(spec, alive_probe)
    assert isinstance(sink, SheprdProgressSink)
    protocol_sink: transport.ProgressSink = sink
    assert protocol_sink is sink
    via_transport = transport.make_progress_sink(spec, alive_probe)
    assert isinstance(via_transport, SheprdProgressSink)


def test_aggregation_across_leads_selectors_and_run_dirs(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    run_c = tmp_path / "run-c"
    for path in (run_a, run_b, run_c):
        path.mkdir()
    sink_a = make_sink(run_root)
    sink_b = make_sink(run_root)
    sink_c = make_sink(run_root)

    sink_a.refresh(TARGET_A, run_a, "w1", make_status("w1", tool="bash"))
    sink_b.refresh(TARGET_B, run_b, "w1", make_status("w1", tool="edit"))
    sink_c.refresh(TARGET_C, run_c, "w1", make_status("w1", tool="bash"))

    llstack_state = state_for_workspace(run_root, "sheprd:Local:llstack")
    workers = workers_of(llstack_state)
    expected_keys = {
        f"{hashlib.sha256(str(run_a).encode('utf-8')).hexdigest()[:12]}:w1",
        f"{hashlib.sha256(str(run_b).encode('utf-8')).hexdigest()[:12]}:w1",
    }
    assert set(workers) == expected_keys
    for entry in workers.values():
        assert isinstance(entry, dict)
        assert set(entry) >= {"run_dir", "name", "tool", "state", "ctx", "started_at"}

    sink_b.clear_worker(TARGET_B, run_b, "w1")
    calls = fake_sheprd.calls()
    assert busy_labels(calls, "llstack") == [
        "w1 · bash",
        "2× w1:bash, w1:edit",
        "w1 · bash",
    ]
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy"]
    assert actions_for(calls, "other") == ["busy"]

    sink_a.refresh(TARGET_A, run_a, "w1", make_status("w1", state="idle"))

    calls = fake_sheprd.calls()
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy", "clear"]
    assert busy_labels(calls, "llstack")[-1] == "w1 · bash"
    assert actions_for(calls, "other") == ["busy"]
    clear_calls = [
        call
        for call in calls
        if call_args(call) == ["progress", "clear"] and workspace_of_call(call) == "llstack"
    ]
    assert len(clear_calls) == 1
    clear_env = call_env(clear_calls[0])
    assert clear_env["HC_TERMINAL_ID"] == "t2"
    assert "HERDR_WORKSPACE_ID" not in clear_env
    llstack_busy = [
        call
        for call in calls
        if call_args(call)[:2] == ["progress", "busy"] and workspace_of_call(call) == "llstack"
    ]
    b_busy_env = call_env(llstack_busy[2])
    assert b_busy_env["HERDR_WORKSPACE_ID"] == "wD"
    assert "HC_TERMINAL_ID" not in b_busy_env
    assert workers_of(state_for_workspace(run_root, "sheprd:Local:llstack")) == {}
    assert len(workers_of(state_for_workspace(run_root, "sheprd:Work PC:other"))) == 1


@pytest.mark.parametrize("state", ["starting", "working", "blocked_ui"])
def test_active_states_report_busy_then_clear_on_idle(
    fake_sheprd: FakeSheprd, tmp_path: Path, state: transport.WorkerState
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state=state))
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy"]
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="idle"))
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy", "clear"]


@pytest.mark.parametrize("state", ["idle", "dead"])
def test_inactive_states_do_not_stay_busy(
    fake_sheprd: FakeSheprd, tmp_path: Path, state: transport.WorkerState
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working"))
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state=state))
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy", "clear"]


def test_refresh_with_none_status_removes_worker(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    sink.refresh(TARGET_A, run_dir, "w1", None)
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy", "clear"]


def test_prunes_dead_stale_entry_and_clears_when_zero_remain(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    run_a.mkdir()
    run_b.mkdir()
    probes: dict[tuple[str, str], transport.Liveness] = {}

    def probe(run_dir: Path, name: str) -> transport.Liveness:
        return probes.get((str(run_dir), name), "alive")

    sink = make_sink(run_root, probe_fn=probe)
    sink.refresh(TARGET_A, run_a, "w1", make_status("w1"))
    sink.refresh(TARGET_B, run_b, "w2", make_status("w2"))
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "2× w1:bash, w2:bash"

    probes[(str(run_a), "w1")] = "dead"
    sink.clear_worker(TARGET_B, run_b, "w2")

    calls = fake_sheprd.calls()
    assert actions_for(calls, "llstack") == ["busy", "busy", "clear"]
    assert workers_of(state_for_workspace(run_root, TARGET_A.workspace_key)) == {}


def test_unknown_liveness_is_not_pruned(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    run_a.mkdir()
    run_b.mkdir()
    probes: dict[tuple[str, str], transport.Liveness] = {(str(run_a), "w1"): "unknown"}

    def probe(run_dir: Path, name: str) -> transport.Liveness:
        return probes.get((str(run_dir), name), "alive")

    sink = make_sink(run_root, probe_fn=probe)
    sink.refresh(TARGET_A, run_a, "w1", make_status("w1"))
    sink.refresh(TARGET_B, run_b, "w2", make_status("w2"))
    sink.refresh(TARGET_B, run_b, "w2", make_status("w2"))
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "2× w1:bash, w2:bash"

    sink.clear_worker(TARGET_B, run_b, "w2")
    calls = fake_sheprd.calls()
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy"]
    assert busy_labels(calls, "llstack")[-1] == "w1 · bash"
    assert len(workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))) == 1


def test_probe_exception_keeps_entry(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    run_a.mkdir()
    run_b.mkdir()

    def probe(run_dir: Path, name: str) -> transport.Liveness:
        if run_dir == run_a:
            raise RuntimeError("probe failed")
        return "alive"

    sink = make_sink(run_root, probe_fn=probe)
    sink.refresh(TARGET_A, run_a, "w1", make_status("w1"))
    sink.refresh(TARGET_B, run_b, "w2", make_status("w2"))
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "2× w1:bash, w2:bash"


def test_refresh_uses_captured_selector_not_os_environ(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HC_TERMINAL_ID", "other")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "wX")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(tmp_path / "run-root")
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    calls = fake_sheprd.calls()
    assert len(calls) == 1
    env = call_env(calls[0])
    assert env["HC_TERMINAL_ID"] == "t2"
    assert "HERDR_WORKSPACE_ID" not in env
    assert set(env) <= {
        "PATH",
        "HOME",
        "USER",
        "XDG_RUNTIME_DIR",
        "TMPDIR",
        "LC_CTYPE",
        "__CF_USER_TEXT_ENCODING",
        "HC_TERMINAL_ID",
    }


def test_none_target_makes_zero_subprocess_calls(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    sink = make_sink(tmp_path / "run-root")
    sink.refresh(None, tmp_path, "w1", make_status("w1"))
    sink.clear_worker(None, tmp_path, "w1")
    assert fake_sheprd.calls() == []


def test_sheprd_nonzero_exit_and_missing_do_not_raise(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_sheprd.set_config(exit_code=5)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(tmp_path / "run-root")
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    sink.clear_worker(TARGET_A, run_dir, "w1")
    assert len(fake_sheprd.calls()) == 1 + progress.DELIVERY_ATTEMPTS

    empty = tmp_path / "empty-bin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("HOME", str(tmp_path / "empty-home"))
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    sink.clear_worker(TARGET_A, run_dir, "w1")


def test_hung_sheprd_times_out_and_state_is_persisted(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    fake_sheprd.set_config(
        busy_sleep_s=5.0,
        busy_sleep_calls=10,
        clear_sleep_s=5.0,
        clear_sleep_calls=10,
    )
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = SheprdProgressSink(run_root, probe_fn=alive_probe, timeout_s=0.3)

    started = time.monotonic()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    assert time.monotonic() - started < 2.0
    state = state_for_workspace(run_root, TARGET_A.workspace_key)
    assert len(workers_of(state)) == 1

    started = time.monotonic()
    sink.clear_worker(TARGET_A, run_dir, "w1")
    assert time.monotonic() - started < 2.0
    assert workers_of(state_for_workspace(run_root, TARGET_A.workspace_key)) == {}


def test_corrupt_state_file_is_tolerated(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))

    progress_root = run_root / "_progress"
    state_files = sorted(progress_root.rglob("state.json"))
    assert len(state_files) == 1
    state_files[0].write_text("not json{{{", encoding="utf-8")

    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="edit"))
    calls = fake_sheprd.calls()
    assert busy_labels(calls, "llstack")[-1] == "w1 · edit"
    payload = state_for_workspace(run_root, TARGET_A.workspace_key)
    assert len(workers_of(payload)) == 1


def test_concurrent_refreshes_with_hung_sheprd_keep_valid_state(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    fake_sheprd.set_config(busy_sleep_s=3.0, busy_sleep_calls=1)
    run_root = tmp_path / "run-root"
    run_a = tmp_path / "run-a"
    run_b = tmp_path / "run-b"
    run_a.mkdir()
    run_b.mkdir()
    sink = SheprdProgressSink(run_root, probe_fn=alive_probe, timeout_s=0.4)
    errors: list[BaseException] = []

    def refresh(run_dir: Path) -> None:
        try:
            sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
        except BaseException as error:  # noqa: B036 - captured for assertion below
            errors.append(error)

    threads = [
        threading.Thread(target=refresh, args=(run_a,)),
        threading.Thread(target=refresh, args=(run_b,)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10.0)
    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    payload = state_for_workspace(run_root, TARGET_A.workspace_key)
    assert len(workers_of(payload)) == 2


def test_lock_contention_is_non_fatal_no_raise(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    fake_sheprd.clear_calls()

    lock_files = [
        path
        for path in sorted((run_root / "_progress").rglob(".progress.flock"))
        if path.parent.name == progress._workspace_digest(TARGET_A.workspace_key)
    ]
    assert len(lock_files) == 1
    contended = SheprdProgressSink(
        run_root, probe_fn=alive_probe, timeout_s=0.5, lock_timeout_s=0.2
    )
    lock = FileLock(lock_files[0], "held by test", timeout_s=5.0)
    lock.acquire()
    try:
        started = time.monotonic()
        contended.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
        contended.clear_worker(TARGET_A, run_dir, "w1")
        assert time.monotonic() - started < 3.0
    finally:
        lock.release()
    assert fake_sheprd.calls() == []


def test_concurrent_final_clears_under_hung_sheprd_commit_all(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    run_dirs = [tmp_path / f"run-{suffix}" for suffix in ("a", "b", "c")]
    for run_dir in run_dirs:
        run_dir.mkdir()
    starter = make_sink(run_root)
    for run_dir in run_dirs:
        starter.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    assert len(workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))) == 3

    fake_sheprd.set_config(
        busy_sleep_s=5.0,
        busy_sleep_calls=999,
        clear_sleep_s=5.0,
        clear_sleep_calls=999,
    )
    fake_sheprd.clear_calls()
    sink = SheprdProgressSink(run_root, probe_fn=alive_probe, timeout_s=0.5, lock_timeout_s=0.35)
    errors: list[BaseException] = []

    def clear(run_dir: Path) -> None:
        try:
            sink.clear_worker(TARGET_A, run_dir, "w1")
        except BaseException as error:  # noqa: B036 - captured for assertion below
            errors.append(error)

    first = threading.Thread(target=clear, args=(run_dirs[0],))
    first.start()
    deadline = time.monotonic() + 2.0
    while not fake_sheprd.calls() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert fake_sheprd.calls()

    others = [threading.Thread(target=clear, args=(run_dir,)) for run_dir in run_dirs[1:]]
    for thread in others:
        thread.start()
    commit_deadline = time.monotonic() + 0.3
    while (
        workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))
        and time.monotonic() < commit_deadline
    ):
        time.sleep(0.01)
    assert workers_of(state_for_workspace(run_root, TARGET_A.workspace_key)) == {}

    for thread in (first, *others):
        thread.join(timeout=10.0)
    assert all(not thread.is_alive() for thread in (first, *others))
    assert errors == []
    assert workers_of(state_for_workspace(run_root, TARGET_A.workspace_key)) == {}


@pytest.mark.parametrize(
    "probe_result,expected_actions,expected_workers",
    [
        ("dead", ["busy", "clear"], 0),
        ("unknown", ["busy"], 1),
        ("alive", ["busy"], 1),
        ("exception", ["busy"], 1),
    ],
)
def test_unknown_refresh_probes_own_entry(
    fake_sheprd: FakeSheprd,
    tmp_path: Path,
    probe_result: str,
    expected_actions: list[str],
    expected_workers: int,
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    probe_values: dict[tuple[str, str], str] = {}

    def probe(entry_run_dir: Path, name: str) -> transport.Liveness:
        value = probe_values.get((str(entry_run_dir), name), "alive")
        if value == "exception":
            raise RuntimeError("probe failed")
        return cast(transport.Liveness, value)

    sink = make_sink(run_root, probe_fn=probe)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working"))
    probe_values[(str(run_dir), "w1")] = probe_result
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="unknown"))
    assert actions_for(fake_sheprd.calls(), "llstack") == expected_actions
    workers = workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))
    assert len(workers) == expected_workers


def test_working_refresh_prunes_own_entry_when_probe_dead(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    probe_state: list[transport.Liveness] = ["alive"]

    def probe(_entry_run_dir: Path, _name: str) -> transport.Liveness:
        return probe_state[0]

    sink = make_sink(run_root, probe_fn=probe)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working"))
    probe_state[0] = "dead"
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working"))
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy", "clear"]
    assert workers_of(state_for_workspace(run_root, TARGET_A.workspace_key)) == {}


def test_transient_state_read_oserror_does_not_clear_active_worker(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working"))
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy"]

    original_read_text = Path.read_text
    calls = {"state_reads": 0}

    def flaky_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self.name == "state.json":
            calls["state_reads"] += 1
            if calls["state_reads"] == 2:
                raise OSError("simulated EIO")
        return original_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working", tool="edit"))
    assert actions_for(fake_sheprd.calls(), "llstack") == ["busy"]
    assert len(workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))) == 1


def test_detached_pipe_child_does_not_extend_timeout(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    fake_sheprd.set_config(
        status_sleep_s=5.0,
        status_sleep_calls=1,
        busy_sleep_s=5.0,
        busy_sleep_calls=1,
        detach_sleep_s=4.0,
        detach_sleep_calls=999,
    )
    started = time.monotonic()
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, timeout_s=0.5)
    assert time.monotonic() - started < 1.2
    assert target == transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")

    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = SheprdProgressSink(run_root, probe_fn=alive_probe, timeout_s=0.5)
    started = time.monotonic()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    assert time.monotonic() - started < 1.2
    assert len(workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))) == 1


def test_invalid_utf8_state_file_is_tolerated(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))

    state_files = sorted((run_root / "_progress").rglob("state.json"))
    assert len(state_files) == 1
    state_files[0].write_bytes(b"\xff\xfe")
    sink.clear_worker(TARGET_A, run_dir, "w1")
    assert workers_of(state_for_workspace(run_root, TARGET_A.workspace_key)) == {}

    state_files[0].write_bytes(b"\xff\xfe")
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    assert actions_for(fake_sheprd.calls(), "llstack")[-1] == "busy"
    assert len(workers_of(state_for_workspace(run_root, TARGET_A.workspace_key))) == 1


def test_compact_label_single_worker_states_and_truncation(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    counter = {"n": 0}

    def fresh() -> tuple[SheprdProgressSink, Path]:
        counter["n"] += 1
        run_root = tmp_path / f"single-{counter['n']}"
        run_dir = tmp_path / f"single-run-{counter['n']}"
        run_dir.mkdir()
        return make_sink(run_root), run_dir

    def last_label() -> str:
        labels = busy_labels(fake_sheprd.calls(), "llstack")
        assert labels
        return labels[-1]

    sink, run_dir = fresh()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="starting", tool=None))
    assert last_label() == "w1 · start"

    sink, run_dir = fresh()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working", tool=None))
    assert last_label() == "w1 · think"

    sink, run_dir = fresh()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working", tool="bash"))
    assert last_label() == "w1 · bash"

    sink, run_dir = fresh()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="blocked_ui", tool="bash"))
    assert last_label() == "! w1 · blocked"

    sink, run_dir = fresh()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working", tool="bash"))
    sink.set_phase(TARGET_A, run_dir, "w1", "check", owner="gate")
    assert last_label() == "w1 · check"
    sink.set_phase(TARGET_A, run_dir, "w1", "fix 1/2", owner="gate")
    assert last_label() == "w1 · fix 1/2"

    sink, run_dir = fresh()
    sink.refresh(
        TARGET_A,
        run_dir,
        "very-long-worker-name-here",
        make_status("very-long-worker-name-here", state="working", tool="bash"),
    )
    label = last_label()
    assert label == "very-long-worker… · bash"
    assert len(label) == 24
    assert "hd: 1 running" not in label


def test_compact_label_multi_worker_tiers(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    def run_case(
        suffix: str,
        specs: list[tuple[str, transport.WorkerState, str | None]],
        expected: str,
    ) -> None:
        run_root = tmp_path / f"multi-{suffix}"
        sink = make_sink(run_root)
        for index, (name, state, tool) in enumerate(specs):
            run_dir = tmp_path / f"multi-{suffix}-{index}"
            run_dir.mkdir()
            sink.refresh(TARGET_A, run_dir, name, make_status(name, state=state, tool=tool))
        labels = busy_labels(fake_sheprd.calls(), "llstack")
        assert labels
        label = labels[-1]
        assert label == expected
        assert len(label) <= 24
        assert "hd: 2 running" not in label
        assert "running" not in label

    run_case(
        "tier1",
        [("w1", "working", "bash"), ("w2", "working", "edit")],
        "2× w1:bash, w2:edit",
    )
    run_case(
        "tier3",
        [("worker-alpha", "working", "bash"), ("worker-beta", "working", "edit")],
        "2× worker-alpha +1",
    )
    run_case(
        "tier2",
        [
            ("w1", "working", "bash"),
            ("w2", "working", "edit"),
            ("w3", "working", "read"),
        ],
        "3× w1, w2, w3",
    )
    run_case(
        "blocked",
        [("w1", "blocked_ui", "bash"), ("w2", "working", "bash")],
        "! w1 blocked (+1)",
    )


def test_sigterm_before_sigkill_cleanup_marker_and_kill_fallback(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert progress.REMOTE_SHIM_TIMEOUT_S == 5.0
    assert progress.DEFAULT_TIMEOUT_S == 2.0
    marker = tmp_path / "sigterm-marker"
    fake_sheprd.clear_calls()
    fake_sheprd.set_config(busy_sleep_s=5.0, busy_sleep_calls=1, sigterm_marker=str(marker))
    run_dir = tmp_path / "run-term"
    run_dir.mkdir()
    sink = SheprdProgressSink(tmp_path / "root-term", probe_fn=alive_probe, timeout_s=0.3)
    started = time.monotonic()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1"))
    assert time.monotonic() - started < 1.2
    assert marker.is_file()

    fake_sheprd.clear_calls()
    fake_sheprd.set_config(busy_sleep_s=5.0, busy_sleep_calls=1, sigterm_ignore=True)
    run_dir2 = tmp_path / "run-kill"
    run_dir2.mkdir()
    sink2 = SheprdProgressSink(tmp_path / "root-kill", probe_fn=alive_probe, timeout_s=0.3)
    started = time.monotonic()
    sink2.refresh(TARGET_A, run_dir2, "w1", make_status("w1"))
    assert time.monotonic() - started < 1.2

    install_remote_shim(fake_sheprd, tmp_path, monkeypatch)
    fake_sheprd.clear_calls()
    fake_sheprd.set_config(status_sleep_s=2.3, status_sleep_calls=1)
    started = time.monotonic()
    target = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"})
    assert time.monotonic() - started >= 2.2
    assert target == TARGET_A


def test_selector_cache_skips_probe_within_ttl_and_keeps_stale_on_failure(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    first = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, run_root=run_root)
    assert first == TARGET_A
    status_calls = [
        call for call in fake_sheprd.calls() if call_args(call) == ["progress", "status", "--json"]
    ]
    assert len(status_calls) == 1
    second = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, run_root=run_root)
    assert second == TARGET_A
    status_calls = [
        call for call in fake_sheprd.calls() if call_args(call) == ["progress", "status", "--json"]
    ]
    assert len(status_calls) == 1

    cache_files = sorted((run_root / "_progress" / "_selectors").glob("*.json"))
    assert len(cache_files) == 1
    data: Any = json.loads(cache_files[0].read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    for key in ("at", "cached_at", "ts", "timestamp"):
        if key in data:
            data[key] = time.time() - 301.0
    if "expires_at" in data:
        data["expires_at"] = time.time() - 1.0
    cache_files[0].write_text(json.dumps(data), encoding="utf-8")

    fake_sheprd.set_config(status_exit=5)
    third = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, run_root=run_root)
    assert third == TARGET_A
    assert third != transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")


def test_resolve_cached_progress_target_never_probes_sheprd(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    resolved = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, run_root=run_root)
    assert resolved == TARGET_A
    fake_sheprd.clear_calls()
    cached = progress.resolve_cached_progress_target({"HC_TERMINAL_ID": "t2"}, run_root=run_root)
    assert cached == TARGET_A
    assert fake_sheprd.calls() == []

    run_root2 = tmp_path / "run-root2"
    run_dir = tmp_path / "run-meta"
    run_dir.mkdir()
    (run_dir / "w1.meta.json").write_text(
        json.dumps({"progress_target": TARGET_C.to_dict()}), encoding="utf-8"
    )
    from_meta = progress.resolve_cached_progress_target(
        {"HERDR_WORKSPACE_ID": "w9"}, run_root=run_root2, run_dir=run_dir, name="w1"
    )
    assert from_meta == TARGET_C
    mismatched = progress.resolve_cached_progress_target(
        {"HC_TERMINAL_ID": "t2"}, run_root=run_root2, run_dir=run_dir, name="w1"
    )
    assert mismatched == transport.ProgressTarget(
        "HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2"
    )
    empty_dir = tmp_path / "run-empty"
    empty_dir.mkdir()
    fallback = progress.resolve_cached_progress_target(
        {"HERDR_WORKSPACE_ID": "w9"}, run_root=run_root2, run_dir=empty_dir, name="w1"
    )
    assert fallback == transport.ProgressTarget(
        "HERDR_WORKSPACE_ID", "w9", "selector:HERDR_WORKSPACE_ID:w9"
    )
    (run_dir / "w2.meta.json").write_text("not json", encoding="utf-8")
    corrupt = progress.resolve_cached_progress_target(
        {"HERDR_WORKSPACE_ID": "w9"}, run_root=run_root2, run_dir=run_dir, name="w2"
    )
    assert corrupt == fallback
    assert progress.resolve_cached_progress_target({}, run_root=run_root2) is None
    assert fake_sheprd.calls() == []


def test_migrates_selector_bucket_to_canonical(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "run-root"
    run1 = tmp_path / "run1"
    run2 = tmp_path / "run2"
    run1.mkdir()
    run2.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink1 = make_sink(run_root)
    sink1.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
    resolved = progress.resolve_progress_target({"HC_TERMINAL_ID": "t2"}, run_root=run_root)
    assert resolved == TARGET_A
    sink2 = make_sink(run_root)
    sink2.refresh(TARGET_A, run2, "w2", make_status("w2", tool="edit"))

    canonical = state_for_workspace(run_root, "sheprd:Local:llstack")
    names = {
        str(entry.get("name"))
        for entry in workers_of(canonical).values()
        if isinstance(entry, dict)
    }
    assert names == {"w1", "w2"}
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "2× w1:bash, w2:edit"
    old = state_for_workspace(run_root, "selector:HC_TERMINAL_ID:t2")
    assert workers_of(old) == {}

    sink1.finish_worker(selector_target, run1, "w1", "ok")
    calls = fake_sheprd.calls()
    assert busy_labels(calls, "llstack")[-1] == "w2 · edit"
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy"]


def test_deduplicates_delivery_within_ttl_and_retries_after_failure(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    busy = [args for args in progress_argv(fake_sheprd.calls()) if args[:2] == ["progress", "busy"]]
    assert busy == [["progress", "busy", "--label", "w1 · bash"]]
    delivered_files = sorted(run_root.rglob("delivered.json"))
    assert len(delivered_files) == 1
    delivered: Any = json.loads(delivered_files[0].read_text(encoding="utf-8"))
    assert delivered["action"] == "busy"
    assert delivered["label"] == "w1 · bash"
    assert isinstance(delivered["at"], (int, float))

    run_root2 = tmp_path / "run-root2"
    run_dir2 = tmp_path / "run2"
    run_dir2.mkdir()
    fake_sheprd.clear_calls()
    fake_sheprd.set_config(exit_code=5)
    sink2 = make_sink(run_root2)
    sink2.refresh(TARGET_A, run_dir2, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_code=0)
    sink2.refresh(TARGET_A, run_dir2, "w1", make_status("w1", tool="bash"))
    busy2 = [
        args for args in progress_argv(fake_sheprd.calls()) if args[:2] == ["progress", "busy"]
    ]
    assert busy2 == [
        ["progress", "busy", "--label", "w1 · bash"],
        ["progress", "busy", "--label", "w1 · bash"],
    ]


def test_gate_phase_and_terminal_outcome_labels(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    outcomes: list[tuple[str, list[str]]] = [
        ("ok", ["progress", "done", "--label", "w1 · ok"]),
        ("fail", ["progress", "failed", "--label", "w1 · fail"]),
        ("err", ["progress", "failed", "--label", "w1 · err"]),
        ("exit", ["progress", "failed", "--label", "w1 · exit"]),
        ("decide", ["progress", "failed", "--label", "w1 · decide"]),
        ("clear", ["progress", "clear"]),
    ]
    for index, (outcome, expected) in enumerate(outcomes):
        run_root = tmp_path / f"term-{index}"
        run_dir = tmp_path / f"term-run-{index}"
        run_dir.mkdir()
        sink = make_sink(run_root)
        sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
        fake_sheprd.clear_calls()
        sink.finish_worker(TARGET_A, run_dir, "w1", outcome)
        assert progress_argv(fake_sheprd.calls()) == [expected]

    run_root = tmp_path / "term-other"
    run_a = tmp_path / "term-other-a"
    run_b = tmp_path / "term-other-b"
    run_a.mkdir()
    run_b.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_a, "w1", make_status("w1", tool="bash"))
    sink.refresh(TARGET_A, run_b, "w2", make_status("w2", tool="edit"))
    fake_sheprd.clear_calls()
    sink.finish_worker(TARGET_A, run_a, "w1", "ok")
    assert progress_argv(fake_sheprd.calls()) == [["progress", "busy", "--label", "w2 · edit"]]

    run_root = tmp_path / "gate-root"
    run_dir = tmp_path / "gate-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.clear_calls()
    sink.set_phase(TARGET_A, run_dir, "w1", "check", owner="gate")
    assert progress_argv(fake_sheprd.calls()) == [["progress", "busy", "--label", "w1 · check"]]
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok", owner="holder")
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="idle"))
    assert progress_argv(fake_sheprd.calls()) == [["progress", "busy", "--label", "w1 · check"]]
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", state="working", tool="edit"))
    assert progress_argv(fake_sheprd.calls())[-1] == [
        "progress",
        "busy",
        "--label",
        "w1 · edit",
    ]
    sink.finish_worker(TARGET_A, run_dir, "w1", "fail", owner="gate")
    assert progress_argv(fake_sheprd.calls())[-1] == [
        "progress",
        "failed",
        "--label",
        "w1 · fail",
    ]


def test_review_f7_truncate_preserves_suffix_at_zero_avail() -> None:
    result = progress._truncate_name("worker", "", " · " + "a" * 20)
    assert result == "… · " + "a" * 20
    assert len(result) == 24


def test_review_f1_delayed_holder_finish_does_not_overwrite_gate_failure(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original_locked = locks._locked

    def run_case(*, guarded: bool, suffix: str) -> None:
        run_root = tmp_path / f"f1-{suffix}"
        run_dir = tmp_path / f"f1-run-{suffix}"
        run_dir.mkdir()
        sink = make_sink(run_root)
        sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
        if guarded:
            sink.set_phase(TARGET_A, run_dir, "w1", "check", owner="gate")
        fake_sheprd.clear_calls()
        paused = [False]

        @contextmanager
        def pause(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
            if lock_path.name == ".delivery.flock" and not paused[0]:
                paused[0] = True
                monkeypatch.setattr(progress, "_locked", original_locked)
                sink.finish_worker(TARGET_A, run_dir, "w1", "fail", owner="gate")
            with original_locked(lock_path, *args, **kwargs) as locked:
                yield locked

        monkeypatch.setattr(progress, "_locked", pause)
        sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
        monkeypatch.setattr(progress, "_locked", original_locked)
        assert progress_argv(fake_sheprd.calls()) == [
            ["progress", "failed", "--label", "w1 · fail"]
        ]

    run_case(guarded=False, suffix="plain")
    run_case(guarded=True, suffix="guarded")


def test_review_f2_selector_delivery_redirects_after_migration(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "f2-root"
    run1 = tmp_path / "f2-run1"
    run2 = tmp_path / "f2-run2"
    run1.mkdir()
    run2.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink = make_sink(run_root)
    original_locked = locks._locked
    paused = [False]

    def migrate() -> None:
        progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
        sink.refresh(TARGET_A, run2, "w2", make_status("w2", tool="bash"))

    @contextmanager
    def pause(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
        if lock_path.name == ".delivery.flock" and not paused[0]:
            paused[0] = True
            monkeypatch.setattr(progress, "_locked", original_locked)
            migrate()
        with original_locked(lock_path, *args, **kwargs) as locked:
            yield locked

    monkeypatch.setattr(progress, "_locked", pause)
    sink.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
    argv = progress_argv(fake_sheprd.calls())
    assert ["progress", "clear"] not in argv
    assert ["progress", "busy", "--label", "2× w1:bash, w2:bash"] in argv
    canonical = state_for_workspace(run_root, TARGET_A.workspace_key)
    names = {
        str(entry.get("name"))
        for entry in workers_of(canonical).values()
        if isinstance(entry, dict)
    }
    assert names == {"w1", "w2"}


def test_review_f3_selector_writer_rechecks_and_upgrades_under_lock(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "f3-root"
    run1 = tmp_path / "f3-run1"
    run2 = tmp_path / "f3-run2"
    run1.mkdir()
    run2.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink = make_sink(run_root)
    original_locked = locks._locked
    paused = [False]

    def migrate() -> None:
        progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
        sink.refresh(TARGET_A, run2, "w2", make_status("w2", tool="bash"))

    @contextmanager
    def pause(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
        if lock_path.name == ".progress.flock" and not paused[0]:
            paused[0] = True
            monkeypatch.setattr(progress, "_locked", original_locked)
            migrate()
        with original_locked(lock_path, *args, **kwargs) as locked:
            yield locked

    monkeypatch.setattr(progress, "_locked", pause)
    sink.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
    canonical = state_for_workspace(run_root, TARGET_A.workspace_key)
    names = {
        str(entry.get("name"))
        for entry in workers_of(canonical).values()
        if isinstance(entry, dict)
    }
    assert names == {"w1", "w2"}
    selector_payloads = [
        payload
        for payload in state_payloads(run_root)
        if payload.get("workspace_key") == selector_target.workspace_key
    ]
    assert all(workers_of(payload) == {} for payload in selector_payloads)
    labels = busy_labels(fake_sheprd.calls(), "llstack")
    assert labels[-1] in {"2× w2:bash, w1:bash", "2× w1:bash, w2:bash"}


def test_review_f4_migration_preserves_selector_on_canonical_oserror(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "f4-root"
    run1 = tmp_path / "f4-run1"
    run2 = tmp_path / "f4-run2"
    run1.mkdir()
    run2.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink = make_sink(run_root)
    sink.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
    original_persist = sink._persist_entries

    def failing_persist(target: transport.ProgressTarget, *args: Any, **kwargs: Any) -> None:
        if target == TARGET_A:
            raise OSError("disk full")
        original_persist(target, *args, **kwargs)

    monkeypatch.setattr(sink, "_persist_entries", failing_persist)
    progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
    sink.refresh(TARGET_A, run2, "w2", make_status("w2", tool="bash"))
    selector_state = state_for_workspace(run_root, selector_target.workspace_key)
    names = {
        str(entry.get("name"))
        for entry in workers_of(selector_state).values()
        if isinstance(entry, dict)
    }
    assert names == {"w1"}


def delivered_for_workspace(run_root: Path, workspace_key: str) -> dict[str, Any]:
    path = run_root / "_progress" / progress._workspace_digest(workspace_key) / "delivered.json"
    parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return cast(dict[str, Any], parsed)


def test_failed_terminal_delivery_is_retried_within_one_call(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "retry-root"
    run_dir = tmp_path / "retry-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_codes={"done": [5, 0]})
    fake_sheprd.clear_calls()
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
    assert progress_argv(fake_sheprd.calls()) == [
        ["progress", "done", "--label", "w1 · ok"],
        ["progress", "done", "--label", "w1 · ok"],
    ]
    delivered = delivered_for_workspace(run_root, TARGET_A.workspace_key)
    assert delivered["action"] == "done"
    assert delivered["label"] == "w1 · ok"


def test_failed_outcome_delivery_is_not_retried_within_one_call(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "failed-root"
    run_dir = tmp_path / "failed-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_codes={"failed": [5, 0]})
    fake_sheprd.clear_calls()
    sink.finish_worker(TARGET_A, run_dir, "w1", "fail")
    assert progress_argv(fake_sheprd.calls()) == [["progress", "failed", "--label", "w1 · fail"]]


def test_terminal_delivery_under_deadline_is_not_retried(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "deadline-root"
    run_dir = tmp_path / "deadline-run"
    run_dir.mkdir()
    sink = SheprdProgressSink(
        run_root, probe_fn=alive_probe, timeout_s=1.0, deadline=time.monotonic() + 30.0
    )
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_codes={"done": [5, 0]})
    fake_sheprd.clear_calls()
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
    assert progress_argv(fake_sheprd.calls()) == [["progress", "done", "--label", "w1 · ok"]]


def test_hung_terminal_delivery_is_retried(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    fake_sheprd.set_config(done_sleep_s=5.0, done_sleep_calls=99)
    run_root = tmp_path / "hung-terminal-root"
    run_dir = tmp_path / "hung-terminal-run"
    run_dir.mkdir()
    sink = SheprdProgressSink(run_root, probe_fn=alive_probe, timeout_s=0.3)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.clear_calls()
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
    assert (
        progress_argv(fake_sheprd.calls())
        == [
            ["progress", "done", "--label", "w1 · ok"],
        ]
        * progress.DELIVERY_ATTEMPTS
    )


def delivery_log_for_workspace(run_root: Path, workspace_key: str) -> str:
    path = run_root / "_progress" / progress._workspace_digest(workspace_key) / "delivery.log"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def test_failed_terminal_delivery_records_why(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "logged-root"
    run_dir = tmp_path / "logged-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_code=5)
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
    log = delivery_log_for_workspace(run_root, TARGET_A.workspace_key)
    assert "done" in log
    assert "w1 · ok" in log
    assert "rc=5" in log


def test_delivery_log_keeps_only_recent_lines(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    run_root = tmp_path / "capped-root"
    run_dir = tmp_path / "capped-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    fake_sheprd.set_config(exit_code=5)
    for index in range(progress.DELIVERY_LOG_LINES + 15):
        sink.finish_worker(TARGET_A, run_dir, f"w{index}", "ok")
    log = delivery_log_for_workspace(run_root, TARGET_A.workspace_key)
    assert len(log.splitlines()) == progress.DELIVERY_LOG_LINES
    assert "w0 " not in log


def test_terminal_delivery_keeps_the_deadline_bound_and_logs_it(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "deadline-timeout-root"
    run_dir = tmp_path / "deadline-timeout-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(done_sleep_s=0.8, done_sleep_calls=99)
    fake_sheprd.clear_calls()
    squeezed = SheprdProgressSink(
        run_root, probe_fn=alive_probe, timeout_s=2.0, deadline=time.monotonic() + 0.2
    )
    started = time.monotonic()
    squeezed.finish_worker(TARGET_A, run_dir, "w1", "ok")
    assert time.monotonic() - started < 1.0
    log = delivery_log_for_workspace(run_root, TARGET_A.workspace_key)
    assert "timeout" in log
    assert "done" in log


def test_pending_terminal_report_is_delivered_on_the_next_report(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "pending-root"
    run_dir = tmp_path / "pending-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_code=5)
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
    delivered = delivered_for_workspace(run_root, TARGET_A.workspace_key)
    assert delivered["action"] == "busy"
    fake_sheprd.set_config(exit_code=0)
    fake_sheprd.clear_calls()
    sink.refresh(TARGET_A, run_dir, "w1", None)
    assert progress_argv(fake_sheprd.calls()) == [["progress", "done", "--label", "w1 · ok"]]
    assert delivered_for_workspace(run_root, TARGET_A.workspace_key)["action"] == "done"


def test_hung_delivery_is_not_retried(fake_sheprd: FakeSheprd, tmp_path: Path) -> None:
    fake_sheprd.set_config(busy_sleep_s=5.0, busy_sleep_calls=99)
    run_root = tmp_path / "hung-root"
    run_dir = tmp_path / "hung-run"
    run_dir.mkdir()
    sink = SheprdProgressSink(run_root, probe_fn=alive_probe, timeout_s=0.3)
    started = time.monotonic()
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    assert time.monotonic() - started < 1.5
    assert progress_argv(fake_sheprd.calls()) == [["progress", "busy", "--label", "w1 · bash"]]


def test_review_f6_failed_holder_delivery_retries_terminal(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "f6-root"
    run_dir = tmp_path / "f6-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    sink.refresh(TARGET_A, run_dir, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_code=5)
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok")
    fake_sheprd.set_config(exit_code=0)
    fake_sheprd.clear_calls()
    sink.finish_worker(TARGET_A, run_dir, "w1", "ok", owner="holder")
    assert progress_argv(fake_sheprd.calls()) == [["progress", "done", "--label", "w1 · ok"]]


def test_review_r1_cache_only_does_not_redirect_selector_delivery(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "r1-root"
    run1 = tmp_path / "r1-run1"
    run1.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink = make_sink(run_root)
    original_locked = locks._locked
    paused = [False]

    @contextmanager
    def pause(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
        if lock_path.name == ".delivery.flock" and not paused[0]:
            paused[0] = True
            monkeypatch.setattr(progress, "_locked", original_locked)
            progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
        with original_locked(lock_path, *args, **kwargs) as locked:
            yield locked

    monkeypatch.setattr(progress, "_locked", pause)
    sink.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
    argv = progress_argv(fake_sheprd.calls())
    assert argv == [["progress", "busy", "--label", "w1 · bash"]]
    assert ["progress", "clear"] not in argv


def test_review_r2_canonical_delivery_serializes_after_inflight_selector(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "r2-root"
    run1 = tmp_path / "r2-run1"
    run2 = tmp_path / "r2-run2"
    run1.mkdir()
    run2.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink = make_sink(run_root)
    original_deliver = sink._deliver
    in_flight = threading.Event()
    release = threading.Event()
    deliver_calls = [0]

    def delayed_deliver(*args: Any, **kwargs: Any) -> None:
        deliver_calls[0] += 1
        if deliver_calls[0] == 1:
            in_flight.set()
            release.wait(timeout=5)
        original_deliver(*args, **kwargs)

    monkeypatch.setattr(sink, "_deliver", delayed_deliver)
    errors: list[BaseException] = []

    def refresh_w1() -> None:
        try:
            sink.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
        except BaseException as error:  # noqa: B036 - captured for assertion below
            errors.append(error)

    def refresh_w2() -> None:
        try:
            sink.refresh(TARGET_A, run2, "w2", make_status("w2", tool="bash"))
        except BaseException as error:  # noqa: B036 - captured for assertion below
            errors.append(error)

    w1_thread = threading.Thread(target=refresh_w1)
    w1_thread.start()
    assert in_flight.wait(timeout=5)
    progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
    w2_thread = threading.Thread(target=refresh_w2)
    w2_thread.start()
    merge_deadline = time.monotonic() + 2.0
    merged = False
    while time.monotonic() < merge_deadline:
        try:
            names = {
                str(entry.get("name"))
                for entry in workers_of(
                    state_for_workspace(run_root, TARGET_A.workspace_key)
                ).values()
                if isinstance(entry, dict)
            }
        except AssertionError:
            names = set()
        if names == {"w1", "w2"}:
            merged = True
            break
        time.sleep(0.01)
    assert merged
    time.sleep(0.1)
    assert progress_argv(fake_sheprd.calls()) == []
    release.set()
    w1_thread.join(timeout=10)
    w2_thread.join(timeout=10)
    assert not w1_thread.is_alive()
    assert not w2_thread.is_alive()
    assert errors == []
    assert progress_argv(fake_sheprd.calls()) == [
        ["progress", "busy", "--label", "w1 · bash"],
        ["progress", "busy", "--label", "2× w1:bash, w2:bash"],
    ]


def test_review_r3_migration_preserves_pending_terminal_retry(
    fake_sheprd: FakeSheprd, tmp_path: Path
) -> None:
    run_root = tmp_path / "r3-root"
    run1 = tmp_path / "r3-run1"
    run1.mkdir()
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink = make_sink(run_root)
    sink.refresh(selector_target, run1, "w1", make_status("w1", tool="bash"))
    fake_sheprd.set_config(exit_code=5)
    sink.finish_worker(selector_target, run1, "w1", "ok")
    fake_sheprd.set_config(exit_code=0)
    fake_sheprd.clear_calls()
    progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
    sink.finish_worker(selector_target, run1, "w1", "ok")
    argv = progress_argv(fake_sheprd.calls())
    assert argv == [["progress", "done", "--label", "w1 · ok"]]
    assert ["progress", "clear"] not in argv


def test_review_r4_failed_marker_write_does_not_resurrect_worker(
    fake_sheprd: FakeSheprd, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "r4-root"
    run_dir = tmp_path / "r4-run"
    run_dir.mkdir()
    sink = make_sink(run_root)
    selector_target = transport.ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    sink.refresh(selector_target, run_dir, "w1", make_status("w1", tool="bash"))
    progress._write_selector_cache(run_root, "HC_TERMINAL_ID", "t2", TARGET_A.workspace_key)
    original_write = sink._write_selector_migrated

    def failing_write(*args: Any, **kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(sink, "_write_selector_migrated", failing_write)
    sink.finish_worker(TARGET_A, run_dir, "w1", "fail", owner="gate")
    monkeypatch.setattr(sink, "_write_selector_migrated", original_write)
    sink.refresh(TARGET_A, run_dir, "w2", make_status("w2", tool="bash"))
    argv = progress_argv(fake_sheprd.calls())
    assert ["progress", "failed", "--label", "w1 · fail"] in argv
    assert ["progress", "busy", "--label", "2× w1:bash, w2:bash"] not in argv
    canonical = state_for_workspace(run_root, TARGET_A.workspace_key)
    names = {
        str(entry.get("name"))
        for entry in workers_of(canonical).values()
        if isinstance(entry, dict)
    }
    assert names == {"w2"}
