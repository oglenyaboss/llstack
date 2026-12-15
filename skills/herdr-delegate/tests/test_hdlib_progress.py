from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib import progress, transport
from hdlib.locks import FileLock
from hdlib.progress import SheprdProgressSink

FAKE_SCRIPT = r"""#!/usr/bin/env python3
import json
import os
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
        "status_stdout": None,
        "busy_sleep_s": 0.0,
        "busy_sleep_calls": 0,
        "clear_sleep_s": 0.0,
        "clear_sleep_calls": 0,
        "status_sleep_s": 0.0,
        "status_sleep_calls": 0,
        "detach_sleep_s": 0.0,
        "detach_sleep_calls": 0,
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
        "hd: 1 running (w1 · bash)",
        "hd: 2 running (w1, w1)",
        "hd: 1 running (w1 · bash)",
    ]
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy"]
    assert actions_for(calls, "other") == ["busy"]

    sink_a.refresh(TARGET_A, run_a, "w1", make_status("w1", state="idle"))

    calls = fake_sheprd.calls()
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy", "clear"]
    assert busy_labels(calls, "llstack")[-1] == "hd: 1 running (w1 · bash)"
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
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "hd: 2 running (w1, w2)"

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
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "hd: 2 running (w1, w2)"

    sink.clear_worker(TARGET_B, run_b, "w2")
    calls = fake_sheprd.calls()
    assert actions_for(calls, "llstack") == ["busy", "busy", "busy", "busy"]
    assert busy_labels(calls, "llstack")[-1] == "hd: 1 running (w1 · bash)"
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
    assert busy_labels(fake_sheprd.calls(), "llstack")[-1] == "hd: 2 running (w1, w2)"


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
    assert len(fake_sheprd.calls()) == 2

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
    assert busy_labels(calls, "llstack")[-1] == "hd: 1 running (w1 · edit)"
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

    lock_files = sorted((run_root / "_progress").rglob(".progress.flock"))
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
        ("unknown", ["busy", "busy"], 1),
        ("alive", ["busy", "busy"], 1),
        ("exception", ["busy", "busy"], 1),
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
