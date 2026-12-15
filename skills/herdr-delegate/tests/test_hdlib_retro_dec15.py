from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib import ask, brief, locks, pi_rpc, progress, verify
from hdlib.errors import HdError
from hdlib.pi_rpc import RpcTransport
from hdlib.transport import Liveness, ProgressTarget, TurnResult, WorkerStatus


class _FakeStdin:
    def __init__(self) -> None:
        self.data = bytearray()

    def write(self, data: bytes) -> int:
        self.data.extend(data)
        return len(data)

    def flush(self) -> None:
        return None


class _FakePi:
    def __init__(self) -> None:
        self.stdin = _FakeStdin()
        self.pid = 424242

    def poll(self) -> int | None:
        return None


class _SlowSink:
    def __init__(self, delay: float) -> None:
        self._delay = delay
        self.started = threading.Event()
        self.calls: list[str] = []

    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        self.started.set()
        time.sleep(self._delay)
        self.calls.append("refresh")

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None:
        self.started.set()
        time.sleep(self._delay)
        self.calls.append("clear")

    def finish_worker(
        self, target: ProgressTarget | None, run_dir: Path, name: str, outcome: str
    ) -> None:
        self.started.set()
        time.sleep(self._delay)
        self.calls.append(f"finish:{outcome}")


def _make_holder(run_dir: Path, sink: _SlowSink | None) -> pi_rpc._Holder:
    run_dir.mkdir(parents=True, exist_ok=True)
    holder = pi_rpc._Holder(run_dir, "w1", 1, run_dir / "launch.json")
    holder._meta = {"generation": 1, "next_turn_id": 1, "state": "idle"}
    holder._ready = True
    holder._pi = cast(Any, _FakePi())
    if sink is not None:
        holder._sink = cast(Any, sink)
    return holder


def test_holder_prompt_and_settled_do_not_wait_for_slow_sink(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    sink = _SlowSink(6.0)
    holder = _make_holder(run_dir, sink)
    holder._stop_timeout_s = 0.2
    try:
        started = time.monotonic()
        response = holder._op_prompt("go")
        prompt_elapsed = time.monotonic() - started
        assert response == {"ok": True, "turn_id": 1}
        assert prompt_elapsed < 1.0
        assert sink.started.wait(timeout=1.0)
        started = time.monotonic()
        holder._on_pi_event({"type": "agent_settled"})
        settled_elapsed = time.monotonic() - started
        assert settled_elapsed < 1.5
        result = pi_rpc._read_turn_file(run_dir, "w1", 1)
        assert result is not None
        assert result.status == "done"
    finally:
        holder._stop_sink_thread()


def test_holder_stop_sink_thread_bounded_with_hung_sink(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    sink = _SlowSink(10.0)
    holder = _make_holder(run_dir, sink)
    holder._schedule_sink_refresh(holder._status_snapshot(state="working"))
    assert sink.started.wait(timeout=1.0)
    started = time.monotonic()
    holder._stop_sink_thread()
    elapsed = time.monotonic() - started
    assert elapsed <= 4.0


def test_holder_schedule_without_sink_is_noop(tmp_path: Path) -> None:
    holder = _make_holder(tmp_path / "run", None)
    holder._schedule_sink_refresh(holder._status_snapshot(state="working"))
    holder._schedule_sink_finish("done")
    holder._schedule_clear_sink()
    assert holder._sink_thread is None
    assert holder._sink_pending is None


def _write_meta(run_dir: Path, meta: dict[str, Any]) -> None:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "w1.meta.json").write_text(json.dumps(meta), encoding="utf-8")


def test_rpc_prompt_recovers_turn_id_after_timeout_when_holder_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write_meta(run_dir, {"generation": 1, "next_turn_id": 1, "state": "idle"})

    def fake_request(
        sock_path: Path, payload: Mapping[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        _write_meta(
            run_dir,
            {
                "generation": 1,
                "next_turn_id": 2,
                "current_turn_id": 1,
                "prompt_text": str(payload.get("text", "")),
                "state": "working",
                "dispatched_turn_id": 1,
                "dispatched_request_id": payload["request_id"],
            },
        )
        raise HdError("timed out talking to worker w1")

    monkeypatch.setattr(pi_rpc, "_request_socket", fake_request)
    assert RpcTransport().prompt(run_dir, "w1", "go") == 1


def test_rpc_prompt_reraises_timeout_when_holder_did_not_accept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write_meta(
        run_dir,
        {"generation": 1, "next_turn_id": 1, "current_turn_id": None, "state": "idle"},
    )

    def fake_request(
        sock_path: Path, payload: Mapping[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        raise HdError("timed out talking to worker w1")

    monkeypatch.setattr(pi_rpc, "_request_socket", fake_request)
    with pytest.raises(HdError, match="timed out talking to worker"):
        RpcTransport().prompt(run_dir, "w1", "go")


def test_rpc_prompt_does_not_recover_other_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write_meta(run_dir, {"generation": 1, "next_turn_id": 1, "state": "idle"})

    def fake_request(
        sock_path: Path, payload: Mapping[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        _write_meta(
            run_dir,
            {
                "generation": 2,
                "next_turn_id": 2,
                "current_turn_id": 1,
                "prompt_text": str(payload.get("text", "")),
                "state": "working",
            },
        )
        raise HdError("timed out talking to worker w1")

    monkeypatch.setattr(pi_rpc, "_request_socket", fake_request)
    with pytest.raises(HdError, match="timed out talking to worker"):
        RpcTransport().prompt(run_dir, "w1", "go")


def _alive_probe(run_dir: Path, name: str) -> Liveness:
    return "alive"


def test_sheprd_finish_delivers_after_phase2_selector_migration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    calls: list[list[str]] = []

    def fake_run(
        args: list[str],
        env_var: str,
        value: str,
        timeout_s: float | None = None,
        base: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str] | None:
        calls.append(list(args))
        return (0, "", "")

    monkeypatch.setattr(progress, "_run_sheprd", fake_run)
    selector_target = ProgressTarget("HC_TERMINAL_ID", "t2", "selector:HC_TERMINAL_ID:t2")
    canonical_target = ProgressTarget("HC_TERMINAL_ID", "t2", "sheprd:Local:llstack")
    sink = progress.SheprdProgressSink(run_root, probe_fn=_alive_probe, timeout_s=1.0)
    status = WorkerStatus(
        name="w1",
        liveness="alive",
        state="working",
        tool="bash",
        ctx="",
        session_file=None,
        generation=1,
        blocked_ui=None,
    )
    sink.refresh(selector_target, run_dir, "w1", status)
    calls.clear()

    def migrate() -> None:
        selector_path = sink._workspace_dir(selector_target) / "state.json"
        digest = hashlib.sha256(selector_path.read_bytes()).hexdigest()
        canonical_path = sink._workspace_dir(canonical_target) / "state.json"
        sink._persist_entries(
            canonical_target,
            canonical_path,
            {},
            {"action": "done", "label": "w1 · ok"},
            digest,
        )
        sink._write_selector_migrated(
            selector_target, selector_path, canonical_target.workspace_key
        )
        calls.clear()

    original_locked = locks._locked
    paused = [False]

    @contextmanager
    def pause(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
        if lock_path.name == ".delivery.flock" and not paused[0]:
            paused[0] = True
            monkeypatch.setattr(progress, "_locked", original_locked)
            migrate()
        with original_locked(lock_path, *args, **kwargs) as locked:
            yield locked

    monkeypatch.setattr(progress, "_locked", pause)
    sink.finish_worker(selector_target, run_dir, "w1", "ok")
    monkeypatch.setattr(progress, "_locked", original_locked)
    assert calls == [["sheprd", "progress", "done", "--label", "w1 · ok"]]


def _worker_brief(scope_block: str) -> str:
    return (
        "Goal: x\n"
        "Context: y\n"
        "Decisions: z\n"
        "Requirements:\n"
        "- R1: a\n"
        "Removes: nothing\n"
        "Traps:\n"
        "- none\n"
        "Acceptance:\n"
        "- Seam: test seam.\n"
        "- R1: input → expected\n"
        f"{scope_block}\n"
        "Check: `pytest -q`\n"
    )


def test_worker_brief_multiline_scope_paths() -> None:
    text = "Scope:\n- `a.py`\n- `b.py`\nCheck: `pytest`"
    assert brief.extract_scope_paths(text) == ["a.py", "b.py"]
    multiline = _worker_brief("Scope:\n- `a.py`\n- `b.py`")
    assert brief.extract_scope_paths(multiline) == ["a.py", "b.py"]
    brief.validate_worker_brief(multiline, "pytest -q")
    assert brief.extract_scope_paths("Scope: `a.py`\nCheck: `pytest`\nScope: `b.py`") == ["a.py"]


def test_worker_brief_scope_without_backticks_in_section_fails() -> None:
    text = _worker_brief("Scope:\nno backticks")
    with pytest.raises(HdError, match="Scope needs at least one backticked path"):
        brief.validate_worker_brief(text, "pytest -q")
    with pytest.raises(HdError, match="Scope: is empty for designer"):
        brief.validate_designer_brief("Scope:\n- `a.py`\nCheck: `pytest -q`\n")


def test_dead_cutover_code_removed() -> None:
    assert not hasattr(ask, "_answer_turn")
    source = Path(pi_rpc.__file__ or "").read_text(encoding="utf-8")
    assert "sink_clear" not in source


_TARGET = ProgressTarget("HC_TERMINAL_ID", "t2", "sheprd:Local:llstack")


def _turn_status(tool: str, turn_id: int) -> WorkerStatus:
    return WorkerStatus(
        name="w1",
        liveness="alive",
        state="working",
        tool=tool,
        ctx="",
        session_file=None,
        generation=1,
        blocked_ui=None,
        turn_id=turn_id,
    )


def _sink_state(sink: progress.SheprdProgressSink) -> dict[str, Any]:
    path = sink._workspace_dir(_TARGET) / "state.json"
    parsed: Any = json.loads(path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    return cast(dict[str, Any], parsed)


def test_designer_scope_header_only_multiline_false() -> None:
    text = "Goal: x\nScope: `src/main.tsx`\nDo not change `**`\n"
    brief.validate_designer_brief(text)
    assert brief.extract_scope_paths(text, multiline=False) == ["src/main.tsx"]
    outside = verify.run_scope(["lib/other.ts"], brief.extract_scope_paths(text, multiline=False))
    assert outside == ["lib/other.ts"]


def test_worker_scope_diagnostic_names_section() -> None:
    text = _worker_brief("Scope:\nno backticks")
    with pytest.raises(HdError) as exc_info:
        brief.validate_worker_brief(text, "pytest -q")
    assert "Scope needs at least one backticked path in the Scope: section" in str(exc_info.value)


class _BrokenStdin:
    def write(self, data: bytes) -> int:
        raise OSError("pi stdin closed")

    def flush(self) -> None:
        return None


class _BrokenPi:
    def __init__(self) -> None:
        self.stdin = _BrokenStdin()
        self.pid = 424243

    def poll(self) -> int | None:
        return None


def test_holder_failed_send_clears_prompt_text_and_never_dispatches(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    holder = _make_holder(run_dir, None)
    holder._pi = cast(Any, _BrokenPi())
    response = holder._op_prompt("go", request_id="req-broken")
    assert response == {"ok": False, "error": "pi stdin closed"}
    assert holder._meta.get("prompt_text") == ""
    assert holder._meta.get("dispatched_turn_id") is None
    assert holder._meta.get("dispatched_request_id") is None
    assert pi_rpc._recover_timed_out_prompt(run_dir, "w1", "req-broken", 1, 1) is None


def test_holder_successful_send_records_dispatched_request(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    holder = _make_holder(run_dir, None)
    response = holder._op_prompt("go", request_id="req-ok")
    assert response == {"ok": True, "turn_id": 1}
    assert holder._meta.get("dispatched_turn_id") == 1
    assert holder._meta.get("dispatched_request_id") == "req-ok"
    assert pi_rpc._recover_timed_out_prompt(run_dir, "w1", "req-ok", 1, 1) == 1
    assert pi_rpc._recover_timed_out_prompt(run_dir, "w1", "other-request", 1, 1) is None


def test_rpc_prompt_unaccepted_meta_is_not_recovered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write_meta(
        run_dir, {"generation": 1, "next_turn_id": 1, "current_turn_id": None, "state": "idle"}
    )

    def fake_request(
        sock_path: Path, payload: Mapping[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        _write_meta(
            run_dir,
            {
                "generation": 1,
                "next_turn_id": 2,
                "current_turn_id": 1,
                "prompt_text": str(payload.get("text", "")),
                "state": "working",
            },
        )
        raise HdError("timed out talking to worker w1")

    monkeypatch.setattr(pi_rpc, "_request_socket", fake_request)
    with pytest.raises(HdError, match="timed out talking to worker"):
        RpcTransport().prompt(run_dir, "w1", "go")


def test_rpc_prompt_concurrent_loser_does_not_steal_winner_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "run"
    _write_meta(
        run_dir, {"generation": 1, "next_turn_id": 1, "current_turn_id": None, "state": "idle"}
    )
    calls: list[dict[str, Any]] = []

    def fake_request(
        sock_path: Path, payload: Mapping[str, Any], timeout_s: float
    ) -> dict[str, Any]:
        calls.append(dict(payload))
        if len(calls) == 1:
            return {"ok": True, "turn_id": 1}
        winner_request: str = str(calls[0]["request_id"])
        _write_meta(
            run_dir,
            {
                "generation": 1,
                "next_turn_id": 2,
                "current_turn_id": None,
                "prompt_text": "first text",
                "state": "idle",
                "dispatched_turn_id": 1,
                "dispatched_request_id": winner_request,
            },
        )
        pi_rpc._persist_turn_result(
            run_dir,
            "w1",
            TurnResult(
                turn_id=1,
                generation=1,
                status="done",
                text="first result",
                error=None,
                ctx="",
                blocked_ui=None,
                session_file=None,
            ),
            winner_request,
        )
        raise HdError("timed out talking to worker w1")

    monkeypatch.setattr(pi_rpc, "_request_socket", fake_request)
    transport = RpcTransport()
    assert transport.prompt(run_dir, "w1", "first text") == 1
    with pytest.raises(HdError, match="timed out talking to worker"):
        transport.prompt(run_dir, "w1", "second text")
    winner_result = pi_rpc._read_turn_file(run_dir, "w1", 1)
    assert winner_result is not None
    assert winner_result.text == "first result"


def test_delayed_holder_refresh_and_finish_do_not_overwrite_gate_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    _write_meta(
        run_dir,
        {
            "generation": 1,
            "next_turn_id": 2,
            "current_turn_id": 1,
            "prompt_text": "go",
            "state": "working",
        },
    )
    deliveries: list[list[str]] = []

    def fake_run(
        args: list[str],
        env_var: str,
        value: str,
        timeout_s: float | None = None,
        base: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str] | None:
        deliveries.append(list(args))
        return (0, "", "")

    monkeypatch.setattr(progress, "_run_sheprd", fake_run)
    sink = progress.SheprdProgressSink(run_root, probe_fn=_alive_probe, timeout_s=1.0)
    holder = _make_holder(run_dir, cast(Any, sink))
    holder._progress_target = _TARGET
    original_locked = locks._locked
    paused_event = threading.Event()
    release_event = threading.Event()
    arm_pause = [True]

    @contextmanager
    def pause_first_flock(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
        if lock_path.name == ".progress.flock" and arm_pause[0]:
            arm_pause[0] = False
            monkeypatch.setattr(progress, "_locked", original_locked)
            paused_event.set()
            release_event.wait(timeout=5.0)
        with original_locked(lock_path, *args, **kwargs) as locked:
            yield locked

    monkeypatch.setattr(progress, "_locked", pause_first_flock)
    try:
        holder._schedule_sink_refresh(_turn_status("bash", 1))
        assert paused_event.wait(timeout=2.0)
        sink.finish_worker(_TARGET, run_dir, "w1", "fail", owner="gate")
        holder._schedule_sink_finish("done", 1)
        release_event.set()
        holder._stop_sink_thread()
    finally:
        release_event.set()
        monkeypatch.setattr(progress, "_locked", original_locked)
    state = _sink_state(sink)
    assert state["terminal"] == {"action": "failed", "label": "w1 · fail"}
    assert ["sheprd", "progress", "done", "--label", "w1 · ok"] not in deliveries
    assert ["sheprd", "progress", "failed", "--label", "w1 · fail"] in deliveries
    sink2 = progress.SheprdProgressSink(run_root, probe_fn=_alive_probe, timeout_s=1.0)
    sink2.refresh(_TARGET, run_dir, "w1", _turn_status("edit", 2))
    state_after = _sink_state(sink2)
    workers = cast(dict[str, Any], state_after["workers"])
    assert len(workers) == 1
    only_entry = cast(dict[str, Any], next(iter(workers.values())))
    assert only_entry["tool"] == "edit"
    assert deliveries[-1] == ["sheprd", "progress", "busy", "--label", "w1 · edit"]


def test_delayed_holder_refresh_same_turn_does_not_clobber_gate_phase(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    _write_meta(
        run_dir, {"generation": 1, "next_turn_id": 2, "current_turn_id": 1, "state": "working"}
    )
    deliveries: list[list[str]] = []

    def fake_run(
        args: list[str],
        env_var: str,
        value: str,
        timeout_s: float | None = None,
        base: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str] | None:
        deliveries.append(list(args))
        return (0, "", "")

    monkeypatch.setattr(progress, "_run_sheprd", fake_run)
    sink = progress.SheprdProgressSink(run_root, probe_fn=_alive_probe, timeout_s=1.0)
    sink.set_phase(_TARGET, run_dir, "w1", "check", owner="gate")
    deliveries.clear()
    sink.refresh(_TARGET, run_dir, "w1", _turn_status("edit", 1))
    state = _sink_state(sink)
    workers = cast(dict[str, Any], state["workers"])
    entry = cast(dict[str, Any], next(iter(workers.values())))
    assert entry["phase"] == "check"
    assert entry["owner"] == "gate"
    sink.refresh(_TARGET, run_dir, "w1", _turn_status("edit", 2))
    state_after = _sink_state(sink)
    entry_after = cast(
        dict[str, Any], next(iter(cast(dict[str, Any], state_after["workers"]).values()))
    )
    assert entry_after["tool"] == "edit"
    assert entry_after["owner"] == "holder"


def test_stop_sink_thread_reaps_hung_shim_and_applies_clear(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    home = tmp_path / "home"
    shim_path = home / ".local" / "state" / "herdr" / "gpui" / "bin" / "herdr-gpui"
    shim_path.parent.mkdir(parents=True)
    pid_path = tmp_path / "shim.pid"
    shim_path.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        f"open({str(pid_path)!r}, 'w').write(str(os.getpid()))\n"
        "if 'busy' in sys.argv:\n"
        "    time.sleep(5.4)\n",
        encoding="utf-8",
    )
    shim_path.chmod(0o755)
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("HOME", str(home))
    sink = progress.SheprdProgressSink(run_root, probe_fn=_alive_probe, timeout_s=None)
    holder = _make_holder(run_dir, cast(Any, sink))
    holder._progress_target = _TARGET
    holder._current_turn_id = 1
    holder._schedule_sink_refresh(
        holder._status_snapshot(state="working", tool="bash", _use_tool_arg=True)
    )
    deadline = time.monotonic() + 3.0
    while not pid_path.is_file() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert pid_path.is_file()
    shim_pid = int(pid_path.read_text(encoding="utf-8"))
    holder._schedule_clear_sink()
    started = time.monotonic()
    holder._stop_sink_thread()
    elapsed = time.monotonic() - started
    assert elapsed <= 3.5
    assert holder._sink_thread is not None
    assert not holder._sink_thread.is_alive()
    with pytest.raises(ProcessLookupError):
        os.kill(shim_pid, 0)
    state = _sink_state(sink)
    assert state["workers"] == {}


def test_coalesced_fast_turn_finish_publishes_done(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_root = tmp_path / "run-root"
    run_dir = tmp_path / "run"
    run_dir.mkdir(parents=True)
    calls: list[list[str]] = []
    clear_started = threading.Event()
    release_clear = threading.Event()

    def fake_run(
        args: list[str],
        env_var: str,
        value: str,
        timeout_s: float | None = None,
        base: Mapping[str, str] | None = None,
    ) -> tuple[int, str, str] | None:
        calls.append(list(args))
        if "clear" in args[1:] and not clear_started.is_set():
            clear_started.set()
            release_clear.wait(timeout=5.0)
        return (0, "", "")

    monkeypatch.setattr(progress, "_run_sheprd", fake_run)
    sink = progress.SheprdProgressSink(run_root, probe_fn=_alive_probe, timeout_s=1.0)
    holder = _make_holder(run_dir, cast(Any, sink))
    holder._progress_target = _TARGET
    try:
        holder._schedule_clear_sink()
        assert clear_started.wait(timeout=2.0)
        holder._current_turn_id = 1
        holder._schedule_sink_refresh(
            holder._status_snapshot(state="working", tool="bash", _use_tool_arg=True)
        )
        holder._schedule_sink_finish("done", 1)
        release_clear.set()
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if ["sheprd", "progress", "done", "--label", "w1 · ok"] in calls:
                break
            time.sleep(0.02)
        assert ["sheprd", "progress", "done", "--label", "w1 · ok"] in calls
        state = _sink_state(sink)
        assert state["terminal"] == {"action": "done", "label": "w1 · ok"}
    finally:
        release_clear.set()
        holder._stop_sink_thread()


class _BlockingSink:
    def __init__(self) -> None:
        self.release = threading.Event()
        self.started = threading.Event()
        self.calls: list[str] = []

    def _wait(self, label: str) -> None:
        self.started.set()
        self.release.wait(timeout=5.0)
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


def _make_paused_holder(run_dir: Path) -> tuple[pi_rpc._Holder, _BlockingSink]:
    sink = _BlockingSink()
    holder = _make_holder(run_dir, None)
    holder._sink = cast(Any, sink)
    holder._schedule_sink_refresh(holder._status_snapshot(state="starting"))
    assert sink.started.wait(timeout=2.0)
    return holder, sink


def test_holder_prompt_tool_event_during_send_not_clobbered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, sink = _make_paused_holder(tmp_path / "run")

    def fake_send(payload: Mapping[str, Any]) -> None:
        holder._on_pi_event({"type": "tool_execution_start", "toolName": "read"})

    monkeypatch.setattr(holder, "_send_pi", fake_send)
    try:
        response = holder._op_prompt("go")
        assert response == {"ok": True, "turn_id": 1}
        pending = holder._sink_pending
        assert pending is not None
        kind, payload = pending
        assert kind == "refresh"
        assert cast(WorkerStatus, payload).tool == "read"
    finally:
        sink.release.set()
        holder._stop_sink_thread()


def test_holder_prompt_settled_during_send_not_clobbered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    holder, sink = _make_paused_holder(tmp_path / "run")

    def fake_send(payload: Mapping[str, Any]) -> None:
        holder._on_pi_event({"type": "agent_settled"})

    monkeypatch.setattr(holder, "_send_pi", fake_send)
    try:
        response = holder._op_prompt("go")
        assert response == {"ok": True, "turn_id": 1}
        assert holder._sink_pending == ("finish", ("done", 1))
    finally:
        sink.release.set()
        holder._stop_sink_thread()


def test_holder_stale_sink_seq_dropped_after_newer_finish(tmp_path: Path) -> None:
    holder, sink = _make_paused_holder(tmp_path / "run")
    try:
        holder._schedule_sink_finish("done", 1, seq=2)
        stale = holder._status_snapshot(state="working", tool=None, _use_tool_arg=True)
        holder._schedule_sink_refresh(stale, seq=1)
        assert holder._sink_pending == ("finish", ("done", 1))
    finally:
        sink.release.set()
        holder._stop_sink_thread()
