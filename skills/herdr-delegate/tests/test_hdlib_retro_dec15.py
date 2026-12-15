from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib import ask, brief, locks, pi_rpc, progress
from hdlib.errors import HdError
from hdlib.pi_rpc import RpcTransport
from hdlib.transport import Liveness, ProgressTarget, WorkerStatus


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
