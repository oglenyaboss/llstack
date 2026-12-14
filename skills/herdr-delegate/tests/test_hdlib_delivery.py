from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

import pytest
from hdlib import delivery, notify
from hdlib.delivery import MAX_COUNT as MAX_COUNT_VALUE
from hdlib.delivery import MAX_PREPARED, DeliveryAdapter, RunResult, progress_label
from hdlib.errors import HdError

SENTINEL = "SENTINEL-SECRET-DO-NOT-LEAK"
RAW_WORKSPACE = "RAW-WORKSPACE-CONTENTS"


class FakeHandle:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.reason = ""

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode


Handler = Callable[[list[str]], RunResult]


class FakeRunner:
    def __init__(self, handler: Handler | None = None) -> None:
        self.handler = handler
        self.run_calls: list[list[str]] = []
        self.run_timeouts: list[float] = []
        self.run_phases: list[str] = []
        self.launch_calls: list[list[str]] = []
        self.launch_phases: list[str] = []
        self.phase = "init"
        self.launch_returncode = 0
        self.launch_error: Exception | None = None

    def run(
        self, argv: Sequence[str], *, timeout: float, workspace_id: str | None = None
    ) -> RunResult:
        call = list(argv)
        self.run_calls.append(call)
        self.run_timeouts.append(timeout)
        self.run_phases.append(self.phase)
        if self.handler is not None:
            return self.handler(call)
        return RunResult(returncode=5)

    def launch(self, argv: Sequence[str]) -> FakeHandle:
        self.launch_calls.append(list(argv))
        self.launch_phases.append(self.phase)
        if self.launch_error is not None:
            raise self.launch_error
        return FakeHandle(self.launch_returncode)

    def launches_matching(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.launch_calls if tuple(call[: len(prefix)]) == prefix]


def make_adapter(runner: FakeRunner, **overrides: Any) -> DeliveryAdapter:
    config: dict[str, Any] = {
        "enabled": True,
        "route": "auto",
        "project": "llstack",
        "runner": runner,
        "env": {},
        "platform": "linux",
        "timeout_s": 0.25,
    }
    config.update(overrides)
    return DeliveryAdapter(**config)


def snap(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "v": 1,
        "session": "wA:pA",
        "generation": 1,
        "revision": 7,
        "phase": "done",
        "active_asks": [],
        "asks": [],
        "attention_id": None,
        "attention_unresolved": False,
        "unread": True,
        "visited": False,
        "delivery_eligible": True,
        "delivery_attempts": 0,
        "pr": None,
        "reviewers": None,
    }
    base.update(overrides)
    return base


def away_pane(pane_id: str = "wA:pA", workspace_id: str = "wA") -> dict[str, Any]:
    return {"pane_id": pane_id, "focused": False, "workspace_id": workspace_id}


def standalone_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"XDG_CACHE_HOME": str(tmp_path / "cache"), "HOME": str(tmp_path / "home")}
    env.update(extra)
    return env


def event(session: str, generation: int, event_id: str, kind: str, **extra: Any) -> dict[str, Any]:
    return {
        "v": 1,
        "session": session,
        "generation": generation,
        "id": event_id,
        "source": "lead",
        "kind": kind,
        **extra,
    }


def platform_handler(
    panes: list[dict[str, Any]] | None = None,
    workspaces: list[dict[str, Any]] | None = None,
    windows: list[dict[str, Any]] | None = None,
    worktree: RunResult | None = None,
) -> Handler:
    pane_body = panes if panes is not None else [away_pane()]
    workspace_body = workspaces if workspaces is not None else []
    window_body = windows if windows is not None else []
    status = worktree or RunResult(
        returncode=0,
        stdout=json.dumps(
            {"workspace": RAW_WORKSPACE, "backend": "herdr", "muted": False, "host_muted": False}
        ),
    )

    def handler(argv: list[str]) -> RunResult:
        if argv[:3] == ["herdr", "pane", "list"]:
            return RunResult(0, stdout=json.dumps({"result": {"panes": pane_body}}))
        if argv[:3] == ["herdr", "workspace", "list"]:
            return RunResult(0, stdout=json.dumps({"result": {"workspaces": workspace_body}}))
        if argv[:3] == ["sheprd", "window", "list"]:
            return RunResult(0, stdout=json.dumps(window_body))
        if argv[:3] == ["sheprd", "worktree", "status"]:
            return status
        return RunResult(returncode=5)

    return handler


def prepared_publish(adapter: DeliveryAdapter, snapshot: Mapping[str, Any]) -> Any:
    assert adapter.focus_probe(snapshot) is False
    return adapter.publish(snapshot)


def test_r1_verified_pr_progress_label_and_silent_launch() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HERDR_PANE_ID": "wA:pA"})
    snapshot = snap(phase="reviewing", pr=128, reviewers=2, active_asks=["a", "b"])
    assert progress_label(snapshot) == "Reviewing PR #128 · 2 agents"
    handle = adapter.publish_progress(snapshot)
    assert handle.wait() == 0
    assert runner.launch_calls == [
        [
            "herdr",
            "pane",
            "report-metadata",
            "wA:pA",
            "--source",
            "hd-notify",
            "--title",
            "Reviewing PR #128 · 2 agents",
        ]
    ]
    assert "--sound" not in runner.launch_calls[0]
    assert runner.launches_matching("sheprd") == []
    assert runner.launches_matching("notify-send") == []
    assert runner.run_calls == []


def test_r1_missing_context_progress_never_fabricates() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HERDR_PANE_ID": "wA:pA"})
    missing = snap(phase="reviewing", pr=None, reviewers=2, active_asks=["a", "b"])
    assert progress_label(missing) == "Reviewing · 2 agents"
    handle = adapter.publish_progress(missing)
    assert handle.wait() == 0
    assert runner.launch_calls[0][7] == "Reviewing · 2 agents"
    assert progress_label(snap(phase="reviewing", pr=True, active_asks=["a"])) == (
        "Reviewing · 1 agent"
    )
    assert progress_label(snap(phase="working")) == "Working"
    assert "PR #" not in progress_label(snap(phase="working", pr="128"))
    assert "PR #" not in progress_label(snap(phase="working", pr=0))


def test_revision_r6_two_adapters_same_workspace_distinct_panes() -> None:
    runner_a = FakeRunner(platform_handler())
    runner_b = FakeRunner(platform_handler())
    adapter_a = make_adapter(runner_a, env={"HERDR_PANE_ID": "wA:pA", "HERDR_WORKSPACE_ID": "wA"})
    adapter_b = make_adapter(runner_b, env={"HERDR_PANE_ID": "wA:pB", "HERDR_WORKSPACE_ID": "wA"})
    assert adapter_a.publish_progress(snap(session="wA:pA", phase="working")).wait() == 0
    assert (
        adapter_b.publish_progress(
            snap(session="wA:pB", phase="reviewing", pr=128, active_asks=["x", "y"])
        ).wait()
        == 0
    )
    assert runner_a.launch_calls == [
        [
            "herdr",
            "pane",
            "report-metadata",
            "wA:pA",
            "--source",
            "hd-notify",
            "--title",
            "Working",
        ]
    ]
    assert runner_b.launch_calls[0][3] == "wA:pB"
    assert runner_b.launch_calls[0][7] == "Reviewing PR #128 · 2 agents"
    for argv in runner_a.launch_calls + runner_b.launch_calls:
        assert "sheprd" not in argv
        assert "--window" not in argv
        assert argv[:3] == ["herdr", "pane", "report-metadata"]
    assert adapter_a.publish_progress(snap(session="wA:pA", phase="idle")).wait() == 0
    assert runner_a.launch_calls[-1] == [
        "herdr",
        "pane",
        "report-metadata",
        "wA:pA",
        "--source",
        "hd-notify",
        "--clear-title",
    ]


def test_revision_r6_progress_requires_own_pane() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={})
    handle = adapter.publish_progress(snap(phase="working"))
    assert handle.wait() != 0
    assert handle.reason == "missing_pane"
    assert runner.launch_calls == []
    assert runner.run_calls == []


def test_r2_focus_probe_exact_pane_and_active_window() -> None:
    panes = [
        {"pane_id": "wA:pA", "focused": True, "workspace_id": "wA"},
        {"pane_id": "wB:pB", "focused": False, "workspace_id": "wB"},
    ]
    workspaces = [
        {"workspace_id": "wA", "focused": True},
        {"workspace_id": "wB", "focused": False},
    ]
    windows = [{"id": 1, "active": True, "workspace": "wA"}]
    adapter = make_adapter(FakeRunner(platform_handler(panes, workspaces, windows)))
    assert adapter.focus_probe(snap(session="wA:pA")) is True
    assert adapter.focus_probe(snap(session="wB:pB")) is False


def test_r2_focused_a_silent_away_b_one_signal_via_notify(tmp_path: Path) -> None:
    panes = [
        {"pane_id": "wA:pA", "focused": True, "workspace_id": "wA"},
        {"pane_id": "wB:pB", "focused": False, "workspace_id": "wB"},
    ]
    workspaces = [
        {"workspace_id": "wA", "focused": True},
        {"workspace_id": "wB", "focused": False},
    ]
    windows = [{"id": 1, "active": True, "workspace": "wA"}]
    runner = FakeRunner(platform_handler(panes, workspaces, windows))
    adapter = make_adapter(runner)
    env = standalone_env(tmp_path)
    notify.start("wA:pA", env=env)
    notify.start("wB:pB", env=env)
    focused = notify.emit(
        event("wA:pA", 1, "done-a", "done"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert focused["reason"] == "focused"
    assert runner.launch_calls == []
    away = notify.emit(
        event("wB:pB", 1, "done-b", "done"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert away["delivered"] is True
    assert len(runner.launches_matching("herdr", "notification", "show")) == 1


def test_r2_visit_retains_question_until_reply(tmp_path: Path) -> None:
    runner = FakeRunner(platform_handler(panes=[away_pane("lead-visit", "wV")]))
    adapter = make_adapter(runner)
    env = standalone_env(tmp_path)
    notify.start("lead-visit", env=env)
    first = notify.emit(
        event("lead-visit", 1, "need-1", "needs_decision"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    attention = first["snapshot"]["attention_id"]
    assert attention == "att-0001"
    assert len(runner.launch_calls) == 1
    notify.emit(event("lead-visit", 1, "visit-1", "visit"), env=env)
    midway = notify.status("lead-visit", env=env)
    assert midway["attention_id"] == attention
    assert midway["visited"] is True
    notify.emit(
        event("lead-visit", 1, "need-2", "needs_decision"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert len(runner.launch_calls) == 1
    done = notify.emit(
        event("lead-visit", 1, "done-1", "done", pr=5),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert done["snapshot"]["attention_id"] == attention
    assert len(runner.launch_calls) == 1
    notify.emit(event("lead-visit", 1, "reply-1", "reply", attention_id=attention), env=env)
    assert notify.status("lead-visit", env=env)["attention_id"] is None
    notify.emit(
        event("lead-visit", 1, "need-3", "blocked"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert len(runner.launch_calls) == 2
    assert runner.launch_calls[-1][-1] == "request"


def test_r2_never_focuses_or_launches_window_focus() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner)
    assert prepared_publish(adapter, snap()).wait() == 0
    assert len(runner.launch_calls) == 1
    for argv in runner.run_calls + runner.launch_calls:
        assert "focus" not in argv
        assert argv[:2] != ["sheprd", "window"] or argv[:3] == ["sheprd", "window", "list"]


def test_r2_ambiguous_focus_fails_closed() -> None:
    panes = [{"pane_id": "wA:pA", "focused": True, "workspace_id": "wA"}]
    workspaces = [{"workspace_id": "wA", "focused": True}]

    def timing_out(argv: list[str]) -> RunResult:
        if argv[:3] == ["sheprd", "window", "list"]:
            return RunResult(returncode=None, timed_out=True)
        return platform_handler(panes, workspaces, [])(argv)

    adapter = make_adapter(FakeRunner(timing_out))
    with pytest.raises(HdError, match="ambiguous"):
        adapter.focus_probe(snap(session="wA:pA"))
    assert adapter.publish(snap(session="wA:pA")).reason == "not_prepared"

    missing = make_adapter(FakeRunner(platform_handler(panes=[], workspaces=[], windows=[])))
    with pytest.raises(HdError, match="ambiguous"):
        missing.focus_probe(snap(session="wA:pA"))

    many_windows = [
        {"id": 1, "active": True, "workspace": "wA"},
        {"id": 2, "active": True, "workspace": "wA"},
    ]
    multi = make_adapter(FakeRunner(platform_handler(panes, workspaces, many_windows)))
    with pytest.raises(HdError, match="ambiguous"):
        multi.focus_probe(snap(session="wA:pA"))


def test_r3_auto_no_window_one_os_attempt() -> None:
    runner = FakeRunner(platform_handler(worktree=RunResult(returncode=5)))
    adapter = make_adapter(runner, route="auto")
    handle = prepared_publish(adapter, snap(pr=128))
    assert handle.wait() == 0
    assert runner.launch_calls == [
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "llstack · Done · PR #128"]
    ]


def test_r3_forced_sheprd_failure_zero_os_fallback() -> None:
    runner = FakeRunner(platform_handler(worktree=RunResult(returncode=5)))
    forced = make_adapter(runner, route="sheprd")
    handle = prepared_publish(forced, snap())
    assert handle.wait() != 0
    assert handle.reason == "sheprd_unavailable"
    assert runner.launch_calls == []
    assert runner.launches_matching("notify-send") == []

    failing = FakeRunner(platform_handler())
    failing.launch_returncode = 3
    adapter = make_adapter(failing, route="sheprd")
    failed = prepared_publish(adapter, snap())
    assert failed.wait() == 3
    assert len(failing.launches_matching("herdr", "notification")) == 1
    assert failing.launches_matching("notify-send") == []


def test_r3_muted_route_zero_fallback_and_zero_launch() -> None:
    for muted_payload in (
        {"workspace": RAW_WORKSPACE, "muted": True, "host_muted": False},
        {"workspace": RAW_WORKSPACE, "muted": False, "host_muted": True},
    ):
        runner = FakeRunner(
            platform_handler(worktree=RunResult(0, stdout=json.dumps(muted_payload)))
        )
        adapter = make_adapter(runner, route="auto")
        handle = prepared_publish(adapter, snap())
        assert handle.wait() != 0
        assert handle.reason == "muted"
        assert runner.launch_calls == []
        assert runner.launches_matching("notify-send") == []


def test_r3_hd_notify_off_suppresses_all_adapter_effects() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HD_NOTIFY": "off", "HERDR_PANE_ID": "wA:pA"})
    assert adapter.publish(snap()).reason == "muted"
    assert adapter.publish_progress(snap(phase="working")).reason == "muted"
    assert adapter.focus_probe(snap()) is False
    assert runner.run_calls == []
    assert runner.launch_calls == []


def test_r3_ambiguous_timeout_and_malformed_status_zero_fallback() -> None:
    timed = FakeRunner(platform_handler(worktree=RunResult(returncode=None, timed_out=True)))
    adapter = make_adapter(timed, route="auto")
    with pytest.raises(HdError, match="ambiguous"):
        adapter.focus_probe(snap())
    assert adapter.publish(snap()).reason == "not_prepared"
    assert timed.launch_calls == []

    malformed = FakeRunner(platform_handler(worktree=RunResult(0, stdout="not-json")))
    adapter = make_adapter(malformed, route="auto")
    with pytest.raises(HdError, match="ambiguous"):
        adapter.focus_probe(snap())
    assert malformed.launch_calls == []

    partial = FakeRunner(
        platform_handler(worktree=RunResult(0, stdout=json.dumps({"workspace": "llstack"})))
    )
    adapter = make_adapter(partial, route="auto")
    with pytest.raises(HdError, match="ambiguous"):
        adapter.focus_probe(snap())
    assert partial.launch_calls == []


def test_r3_duplicate_return_zero_additional_sounds() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner)
    done = snap()
    assert prepared_publish(adapter, done).wait() == 0
    duplicate = adapter.publish(dict(done))
    assert duplicate.wait() != 0
    assert duplicate.reason == "not_prepared"
    assert len(runner.launch_calls) == 1


def test_r3_new_work_during_focus_probe_zero_stale_launches(tmp_path: Path) -> None:
    panes = [{"pane_id": "wB:pB", "focused": False, "workspace_id": "wB"}]
    runner = FakeRunner(platform_handler(panes=panes))
    adapter = make_adapter(runner)
    env = standalone_env(tmp_path)
    notify.start("wB:pB", env=env)

    def probe(snapshot: Mapping[str, Any]) -> bool:
        notify.emit(
            event("wB:pB", 1, "new-work", "progress", phase="working"),
            env=env,
        )
        return adapter.focus_probe(snapshot)

    result = notify.emit(
        event("wB:pB", 1, "need-1", "needs_decision"),
        env=env,
        delivery=adapter,
        focus_probe=probe,
    )
    assert result["superseded"] is True
    assert result["delivered"] is False
    assert runner.launch_calls == []
    assert notify.status("wB:pB", env=env)["delivery_attempts"] == 0


def test_r3_disabled_by_default_and_no_module_level_publish(tmp_path: Path) -> None:
    assert getattr(delivery, "publish", None) is None
    runner = FakeRunner(platform_handler())
    adapter = DeliveryAdapter(runner=runner, env={"HERDR_PANE_ID": "wA:pA"}, platform="linux")
    assert adapter.enabled is False
    assert adapter.publish(snap()).reason == "disabled"
    assert adapter.publish_progress(snap(phase="working")).reason == "disabled"
    assert adapter.focus_probe(snap()) is False
    assert runner.run_calls == []
    assert runner.launch_calls == []

    env = standalone_env(tmp_path)
    notify.start("lead-auto", env=env)
    result = notify.emit(event("lead-auto", 1, "done-1", "done"), env=env)
    assert result["accepted"] is True
    assert result["delivered"] is False
    assert result["delivery_attempted"] is False
    assert result["snapshot"]["delivery_attempts"] == 0


def test_r3_bounded_runner_calls_and_invalid_config() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, timeout_s=0.25)
    runs_before = len(runner.run_calls)
    assert prepared_publish(adapter, snap()).wait() == 0
    assert len(runner.run_calls) > runs_before
    assert runner.run_timeouts
    assert all(timeout == 0.25 for timeout in runner.run_timeouts)
    with pytest.raises(HdError, match="route"):
        make_adapter(FakeRunner(), route="carrier-pigeon")
    with pytest.raises(HdError, match="timeout"):
        make_adapter(FakeRunner(), timeout_s=0)
    with pytest.raises(HdError, match="project"):
        make_adapter(FakeRunner(), project="bad\nproject")


def test_r4_sentinel_never_in_argv_storage_or_repr() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner)
    dirty = snap(
        pr=128,
        detail=f"{SENTINEL}; rm -rf / $(touch /tmp/pwned)",
        log=SENTINEL,
        error=SENTINEL,
        token=SENTINEL,
        title=SENTINEL,
    )
    handle = prepared_publish(adapter, dirty)
    assert handle.wait() == 0
    argv = runner.launch_calls[0]
    joined = " ".join(argv)
    assert SENTINEL not in joined
    assert RAW_WORKSPACE not in joined
    assert "rm -rf" not in joined
    assert "$(" not in joined
    assert argv == [
        "herdr",
        "notification",
        "show",
        "Done",
        "--body",
        "llstack · Done · PR #128",
        "--sound",
        "done",
    ]
    assert SENTINEL not in repr(vars(adapter))
    assert RAW_WORKSPACE not in repr(vars(adapter))
    bad_pr_runner = FakeRunner(platform_handler())
    second = make_adapter(bad_pr_runner)
    assert prepared_publish(second, snap(pr=f"128 {SENTINEL}", revision=11)).wait() == 0
    flat = [item for call in bad_pr_runner.launch_calls for item in call]
    assert SENTINEL not in " ".join(flat)
    assert RAW_WORKSPACE not in " ".join(flat)


def test_r4_distinct_done_and_attention_signals_linux() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner)
    assert prepared_publish(adapter, snap(phase="done")).wait() == 0
    blocked = snap(
        phase="blocked", attention_id="att-0001", attention_unresolved=True, pr=7, revision=8
    )
    assert prepared_publish(adapter, blocked).wait() == 0
    decision = snap(
        phase="needs_decision",
        attention_id="att-0002",
        attention_unresolved=True,
        revision=9,
    )
    assert prepared_publish(adapter, decision).wait() == 0
    assert runner.launch_calls[0] == [
        "herdr",
        "notification",
        "show",
        "Done",
        "--body",
        "llstack · Done",
        "--sound",
        "done",
    ]
    assert runner.launch_calls[1][3] == "Blocked"
    assert runner.launch_calls[1][5] == "llstack · Blocked · PR #7"
    assert runner.launch_calls[1][-1] == "request"
    assert runner.launch_calls[2][3] == "Needs decision"
    assert runner.launch_calls[2][-1] == "request"

    os_runner = FakeRunner(platform_handler())
    os_adapter = make_adapter(os_runner, route="os")
    assert prepared_publish(os_adapter, snap(phase="blocked", attention_id="att-9")).wait() == 0
    assert os_runner.launch_calls == [
        ["notify-send", "-a", "hd", "-u", "critical", "Blocked", "llstack · Blocked"]
    ]
    assert os_runner.launches_matching("sheprd", "worktree") == []


def test_r4_macos_deferred_no_launch() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, platform="darwin", env={"HERDR_PANE_ID": "wA:pA"})
    assert adapter.publish(snap()).reason == "unsupported_platform"
    assert adapter.publish_progress(snap(phase="working")).reason == "unsupported_platform"
    assert adapter.focus_probe(snap()) is False
    assert runner.run_calls == []
    assert runner.launch_calls == []


def test_seam_notify_records_receipt_once_with_adapter(tmp_path: Path) -> None:
    runner = FakeRunner(platform_handler(panes=[away_pane("lead-seam", "wS")]))
    adapter = make_adapter(runner)
    env = standalone_env(tmp_path)
    notify.start("lead-seam", env=env)
    payload = event("lead-seam", 1, "done-1", "done", pr=42, reviewers=2)
    result = notify.emit(payload, env=env, delivery=adapter, focus_probe=adapter.focus_probe)
    assert result["delivered"] is True
    assert result["snapshot"]["delivery_attempts"] == 1
    assert notify.status("lead-seam", env=env)["delivery_eligible"] is False
    replay = notify.emit(payload, env=env, delivery=adapter, focus_probe=adapter.focus_probe)
    assert replay["accepted"] is False
    assert replay["reason"] == "duplicate"
    assert len(runner.launch_calls) == 1


def test_revision_runs_outside_locked_launch_via_real_emit(tmp_path: Path) -> None:
    runner = FakeRunner(platform_handler(panes=[away_pane("lead-rev", "wR")]))
    adapter = make_adapter(runner)

    class RecordingDelivery:
        def publish(self, snapshot: dict[str, Any]) -> Any:
            runner.phase = "publish"
            return adapter.publish(snapshot)

    def probe(snapshot: Mapping[str, Any]) -> bool:
        runner.phase = "probe"
        return adapter.focus_probe(snapshot)

    env = standalone_env(tmp_path)
    notify.start("lead-rev", env=env)
    result = notify.emit(
        event("lead-rev", 1, "done-1", "done", pr=128),
        env=env,
        delivery=RecordingDelivery(),
        focus_probe=probe,
    )
    assert result["delivered"] is True
    assert runner.run_calls
    assert all(phase == "probe" for phase in runner.run_phases)
    assert runner.launch_phases == ["publish"]
    assert runner.launch_calls[0] == [
        "herdr",
        "notification",
        "show",
        "Done",
        "--body",
        "llstack · Done · PR #128",
        "--sound",
        "done",
    ]


def test_revision_stale_preparation_cannot_be_used_for_newer_revision() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner)
    stale = snap(revision=7)
    newer = snap(revision=8)
    assert adapter.focus_probe(stale) is False
    runs_after_probe = len(runner.run_calls)
    rejected = adapter.publish(newer)
    assert rejected.wait() != 0
    assert rejected.reason == "not_prepared"
    assert len(runner.run_calls) == runs_after_probe
    assert runner.launch_calls == []
    assert adapter.publish(stale).wait() == 0
    assert len(runner.launch_calls) == 1
    assert adapter.publish(stale).reason == "not_prepared"
    assert len(runner.launch_calls) == 1


def test_revision_disabled_probe_does_not_mark_focused_via_real_emit(tmp_path: Path) -> None:
    panes = [{"pane_id": "lead-dis", "focused": True, "workspace_id": "wD"}]
    workspaces = [{"workspace_id": "wD", "focused": True}]
    windows = [{"id": 1, "active": True, "workspace": "wD"}]
    runner = FakeRunner(platform_handler(panes, workspaces, windows))
    adapter = DeliveryAdapter(runner=runner, env={}, platform="linux", project="llstack")
    assert adapter.focus_probe(snap(session="lead-dis")) is False
    assert runner.run_calls == []
    env = standalone_env(tmp_path)
    notify.start("lead-dis", env=env)
    result = notify.emit(
        event("lead-dis", 1, "done-1", "done"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert result["reason"] == "delivery_failed"
    assert result["delivered"] is False
    assert result["snapshot"]["unread"] is True
    assert runner.launch_calls == []


def test_revision_auto_definite_unavailable_fallback_via_real_emit(tmp_path: Path) -> None:
    runner = FakeRunner(
        platform_handler(
            panes=[away_pane("lead-auto5", "wA5")],
            worktree=RunResult(returncode=5),
        )
    )
    adapter = make_adapter(runner, route="auto")
    env = standalone_env(tmp_path)
    notify.start("lead-auto5", env=env)
    result = notify.emit(
        event("lead-auto5", 1, "done-1", "done", pr=128),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert result["delivered"] is True
    assert runner.launch_calls == [
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "llstack · Done · PR #128"]
    ]
    assert runner.launches_matching("herdr", "notification") == []


def reworking_ask(round_value: Any = 1, limit_value: Any = 2, **extra: Any) -> dict[str, Any]:
    ask: dict[str, Any] = {
        "ask_id": "a",
        "phase": "reworking",
        "generation": 1,
        "origin_generation": 1,
        "rework_round": round_value,
        "rework_limit": limit_value,
    }
    ask.update(extra)
    return ask


def test_round_valid_fraction_starts_label_and_retains_agent_count() -> None:
    snapshot = snap(
        phase="reworking",
        active_asks=["a"],
        asks=[reworking_ask(1, 2)],
    )
    label = progress_label(snapshot)
    assert label.startswith("Reworking · 1/2")
    assert label == "Reworking · 1/2 · 1 agent"


def test_round_valid_fraction_with_pr_and_other_asks_retains_count() -> None:
    other = {"ask_id": "b", "phase": "working", "generation": 1, "origin_generation": 1}
    snapshot = snap(
        phase="reworking",
        pr=128,
        active_asks=["a", "b"],
        asks=[reworking_ask(1, 2), other],
    )
    label = progress_label(snapshot)
    assert label.startswith("Reworking · 1/2")
    assert label == "Reworking · 1/2 PR #128 · 2 agents"


def test_round_valid_boundary_round_equals_limit_at_max() -> None:
    snapshot = snap(
        phase="reworking",
        active_asks=["a"],
        asks=[reworking_ask(MAX_COUNT_VALUE, MAX_COUNT_VALUE)],
    )
    assert progress_label(snapshot) == f"Reworking · {MAX_COUNT_VALUE}/{MAX_COUNT_VALUE} · 1 agent"


def test_round_invalid_or_missing_fields_no_fraction() -> None:
    base_asks = [reworking_ask(1, 2)]
    variants: list[list[dict[str, Any]]] = [
        [reworking_ask(0, 2)],
        [reworking_ask(-1, 2)],
        [reworking_ask("1", 2)],
        [reworking_ask(True, 2)],
        [reworking_ask(1.0, 2)],
        [reworking_ask(1, 0)],
        [reworking_ask(1, "2")],
        [reworking_ask(1, MAX_COUNT_VALUE + 1)],
        [reworking_ask(3, 2)],
        [{"ask_id": "a", "phase": "reworking"}],
        [reworking_ask(1, 2, rework_round=f"1 {SENTINEL}")],
    ]
    for asks in variants:
        snapshot = snap(phase="reworking", active_asks=["a"], asks=asks)
        label = progress_label(snapshot)
        assert "/" not in label
        assert SENTINEL not in label
        assert label == "Reworking · 1 agent"
    assert progress_label(snap(phase="reworking", active_asks=["a"], asks=base_asks)) == (
        "Reworking · 1/2 · 1 agent"
    )


def test_round_ambiguous_or_absent_reworking_ask_no_fraction() -> None:
    two = snap(
        phase="reworking",
        active_asks=["a", "b"],
        asks=[reworking_ask(1, 2), reworking_ask(1, 3, ask_id="b")],
    )
    assert progress_label(two) == "Reworking · 2 agents"
    none_reworking = snap(
        phase="reworking",
        active_asks=["a"],
        asks=[dict(reworking_ask(1, 2), phase="working")],
    )
    assert progress_label(none_reworking) == "Reworking · 1 agent"
    empty = snap(phase="reworking", active_asks=["a"], asks=[])
    assert progress_label(empty) == "Reworking · 1 agent"


def test_round_nonreworking_phase_no_fraction() -> None:
    for phase in ("working", "reviewing", "verifying", "done"):
        snapshot = snap(phase=phase, active_asks=["a"], asks=[reworking_ask(1, 2)])
        label = progress_label(snapshot)
        assert "/" not in label


def test_round_progress_title_via_publish_progress() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HERDR_PANE_ID": "wA:pA"})
    snapshot = snap(
        phase="reworking",
        active_asks=["a"],
        asks=[reworking_ask(2, 3)],
    )
    assert adapter.publish_progress(snapshot).wait() == 0
    assert runner.launch_calls == [
        [
            "herdr",
            "pane",
            "report-metadata",
            "wA:pA",
            "--source",
            "hd-notify",
            "--title",
            "Reworking · 2/3 · 1 agent",
        ]
    ]


def test_revision_no_raw_workspace_contents_in_signal() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, project="trusted-proj")
    assert prepared_publish(adapter, snap(pr=9)).wait() == 0
    joined = " ".join(item for call in runner.launch_calls for item in call)
    assert RAW_WORKSPACE not in joined
    assert "trusted-proj" in joined
    assert RAW_WORKSPACE not in repr(vars(adapter))


def test_review_f1_forced_os_respects_both_mute_flags_via_real_emit(tmp_path: Path) -> None:
    payloads = (
        {"workspace": RAW_WORKSPACE, "muted": True, "host_muted": False},
        {"workspace": RAW_WORKSPACE, "muted": False, "host_muted": True},
        {"workspace": RAW_WORKSPACE, "muted": True, "host_muted": True},
    )
    for index, muted_payload in enumerate(payloads):
        runner = FakeRunner(
            platform_handler(
                panes=[away_pane("lead-f1", "wF1")],
                worktree=RunResult(0, stdout=json.dumps(muted_payload)),
            )
        )
        adapter = make_adapter(runner, route="os")
        env = standalone_env(tmp_path / f"case{index}")
        notify.start("lead-f1", env=env)
        result = notify.emit(
            event("lead-f1", 1, "done-1", "done"),
            env=env,
            delivery=adapter,
            focus_probe=adapter.focus_probe,
        )
        assert result["delivered"] is False
        assert result["reason"] == "delivery_failed"
        assert result["snapshot"]["unread"] is True
        assert result["snapshot"]["delivery_attempts"] == 1
        assert runner.launch_calls == []
        assert runner.launches_matching("notify-send") == []


def test_review_f2_interleaved_probes_both_launch_once_via_real_emit(tmp_path: Path) -> None:
    panes = [away_pane("lead-a2", "wA"), away_pane("lead-b2", "wB")]
    runner = FakeRunner(platform_handler(panes=panes))
    adapter = make_adapter(runner)
    env = standalone_env(tmp_path)
    notify.start("lead-a2", env=env)
    notify.start("lead-b2", env=env)
    nested_done: dict[str, Any] = {}

    def probe(snapshot: Mapping[str, Any]) -> bool:
        focused = adapter.focus_probe(snapshot)
        if snapshot.get("session") == "lead-a2" and not nested_done:
            nested_done.update(
                notify.emit(
                    event("lead-b2", 1, "done-b", "done"),
                    env=env,
                    delivery=adapter,
                    focus_probe=adapter.focus_probe,
                )
            )
        return focused

    result_a = notify.emit(
        event("lead-a2", 1, "done-a", "done"),
        env=env,
        delivery=adapter,
        focus_probe=probe,
    )
    assert nested_done["delivered"] is True
    assert result_a["delivered"] is True
    assert result_a["snapshot"]["delivery_attempts"] == 1
    assert nested_done["snapshot"]["delivery_attempts"] == 1
    assert len(runner.launch_calls) == 2
    assert len(runner.launches_matching("herdr", "notification", "show")) == 2


def test_review_f3_selected_pane_absent_sheprd_auto_one_os_via_real_emit(tmp_path: Path) -> None:
    panes = [{"pane_id": "lead-f3", "focused": True, "workspace_id": "wF3"}]
    workspaces = [{"workspace_id": "wF3", "focused": True}]
    runner = FakeRunner(
        platform_handler(
            panes,
            workspaces,
            windows=[],
            worktree=RunResult(returncode=3),
        )
    )

    base_handler = runner.handler

    def handler(argv: list[str]) -> RunResult:
        if argv[:2] == ["sheprd", "window"]:
            return RunResult(returncode=3)
        return base_handler(argv) if base_handler else RunResult(returncode=5)

    runner.handler = handler
    adapter = make_adapter(runner, route="auto")
    assert adapter.focus_probe(snap(session="lead-f3")) is False
    runner.launch_calls.clear()
    env = standalone_env(tmp_path)
    notify.start("lead-f3", env=env)
    result = notify.emit(
        event("lead-f3", 1, "done-1", "done", pr=3),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert result["delivered"] is True
    assert runner.launch_calls == [
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "llstack · Done · PR #3"]
    ]
    assert runner.launches_matching("herdr", "notification") == []


def test_review_f4_missing_launch_result_no_receipt_via_real_emit(tmp_path: Path) -> None:
    class NoneLaunchRunner(FakeRunner):
        def launch(self, argv: Sequence[str]) -> Any:
            self.launch_calls.append(list(argv))
            self.launch_phases.append(self.phase)
            return None

    runner = NoneLaunchRunner(platform_handler(panes=[away_pane("lead-f4", "wF4")]))
    adapter = make_adapter(runner, route="os")
    env = standalone_env(tmp_path)
    notify.start("lead-f4", env=env)
    result = notify.emit(
        event("lead-f4", 1, "done-1", "done"),
        env=env,
        delivery=adapter,
        focus_probe=adapter.focus_probe,
    )
    assert result["delivered"] is False
    assert result["reason"] == "delivery_failed"
    assert result["delivery_attempted"] is True
    assert result["snapshot"]["delivery_attempts"] == 1
    assert result["snapshot"]["delivery_eligible"] is True
    assert result["snapshot"]["unread"] is True
    assert len(runner.launch_calls) == 1


def test_capacity_focused_generations_do_not_evict_away_prep_via_real_emit(
    tmp_path: Path,
) -> None:
    panes = [
        away_pane("lead-acap", "wA"),
        {"pane_id": "lead-bcap", "focused": True, "workspace_id": "wB"},
    ]
    workspaces = [
        {"workspace_id": "wA", "focused": False},
        {"workspace_id": "wB", "focused": True},
    ]
    windows = [{"id": 1, "active": True, "workspace": "wB"}]
    runner = FakeRunner(platform_handler(panes, workspaces, windows))
    adapter = make_adapter(runner)
    env = standalone_env(tmp_path)
    notify.start("lead-acap", env=env)
    focused_results: list[dict[str, Any]] = []

    def probe(snapshot: Mapping[str, Any]) -> bool:
        focused = adapter.focus_probe(snapshot)
        if snapshot.get("session") == "lead-acap" and not focused_results:
            for _index in range(MAX_PREPARED):
                started = notify.start("lead-bcap", env=env)
                generation = int(started["generation"])
                focused_results.append(
                    notify.emit(
                        event("lead-bcap", generation, f"done-b-{generation}", "done"),
                        env=env,
                        delivery=adapter,
                        focus_probe=adapter.focus_probe,
                    )
                )
        return focused

    result_a = notify.emit(
        event("lead-acap", 1, "done-a", "done"),
        env=env,
        delivery=adapter,
        focus_probe=probe,
    )
    assert len(focused_results) == MAX_PREPARED
    assert all(item["reason"] == "focused" for item in focused_results)
    assert all(item["delivered"] is False for item in focused_results)
    assert result_a["delivered"] is True
    assert result_a["snapshot"]["delivery_attempts"] == 1
    assert len(runner.launch_calls) == 1
    assert runner.launch_calls[0][:3] == ["herdr", "notification", "show"]


def test_capacity_full_of_away_reservations_raises_at_probe_without_eviction() -> None:
    panes = [away_pane(f"s{index}", "wA") for index in range(MAX_PREPARED + 1)]
    runner = FakeRunner(platform_handler(panes=panes))
    adapter = make_adapter(runner)
    for index in range(MAX_PREPARED):
        assert adapter.focus_probe(snap(session=f"s{index}")) is False
    assert adapter.focus_probe(snap(session="s0")) is False
    with pytest.raises(HdError):
        adapter.focus_probe(snap(session=f"s{MAX_PREPARED}"))
    assert adapter.publish(snap(session=f"s{MAX_PREPARED}")).reason == "not_prepared"
    assert adapter.publish(snap(session="s0")).wait() == 0
    assert adapter.publish(snap(session=f"s{MAX_PREPARED - 1}")).wait() == 0
    assert len(runner.launch_calls) == 2


def test_capacity_focused_result_discards_matching_key_without_caching() -> None:
    pane = {"pane_id": "wA:pA", "focused": False, "workspace_id": "wA"}
    workspaces = [{"workspace_id": "wA", "focused": True}]
    windows = [{"id": 1, "active": True, "workspace": "wA"}]
    runner = FakeRunner(platform_handler([pane], workspaces, windows))
    adapter = make_adapter(runner)
    assert adapter.focus_probe(snap()) is False
    pane["focused"] = True
    assert adapter.focus_probe(snap()) is True
    rejected = adapter.publish(snap())
    assert rejected.wait() != 0
    assert rejected.reason == "not_prepared"
    assert runner.launch_calls == []


def test_capacity_newer_same_session_revision_replaces_only_older_stale() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner)
    for revision in range(7, 7 + MAX_PREPARED + 6):
        assert adapter.focus_probe(snap(revision=revision)) is False
    assert adapter.publish(snap(revision=7)).reason == "not_prepared"
    assert adapter.publish(snap(revision=7 + MAX_PREPARED + 5)).wait() == 0
    assert len(runner.launch_calls) == 1


RecordedCalls = list[tuple[list[str], Optional[dict[str, str]]]]


def _fail_on_launch(argv: Any, **kwargs: Any) -> Any:
    pytest.fail(f"unexpected launch: {list(argv)}")


def _install_real_runner_patches(
    monkeypatch: pytest.MonkeyPatch,
    panes: list[dict[str, Any]],
) -> RecordedCalls:
    run_calls: RecordedCalls = []

    def fake_run(argv: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        call = list(argv)
        env = kwargs.get("env")
        run_calls.append((call, dict(env) if env is not None else None))
        if call[:3] == ["herdr", "pane", "list"]:
            return subprocess.CompletedProcess(
                argv, 0, stdout=json.dumps({"result": {"panes": panes}}), stderr=""
            )
        if call[:3] == ["sheprd", "worktree", "status"]:
            source = env if env is not None else os.environ
            workspace = source.get("HERDR_WORKSPACE_ID", "")
            payload = {"workspace": workspace, "muted": workspace == "w2", "host_muted": False}
            return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(payload), stderr="")
        return subprocess.CompletedProcess(argv, 5, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(subprocess, "Popen", _fail_on_launch)
    return run_calls


def _status_calls(calls: RecordedCalls) -> RecordedCalls:
    return [call for call in calls if call[0][:3] == ["sheprd", "worktree", "status"]]


@pytest.mark.parametrize("route", ["auto", "os"])
@pytest.mark.parametrize(
    "caller_env",
    [
        {"HC_TERMINAL_ID": "term-1"},
        {"HERDR_WORKSPACE_ID": "w1", "HC_TERMINAL_ID": "term-1"},
    ],
    ids=["missing-workspace", "stale-w1"],
)
def test_r1_muted_w2_status_bound_to_pane_workspace_real_runner(
    monkeypatch: pytest.MonkeyPatch, route: str, caller_env: dict[str, str]
) -> None:
    panes = [away_pane("w1:p1", "w1"), away_pane("w2:p1", "w2")]
    run_calls = _install_real_runner_patches(monkeypatch, panes)
    configured = dict(caller_env)
    original = dict(configured)
    environ_before = (os.environ.get("HERDR_WORKSPACE_ID"), os.environ.get("HC_TERMINAL_ID"))
    adapter = DeliveryAdapter(
        enabled=True, route=route, project="llstack", env=configured, platform="linux"
    )
    muted_snapshot = snap(session="w2:p1")
    assert adapter.focus_probe(muted_snapshot) is False
    statuses = _status_calls(run_calls)
    assert len(statuses) == 1
    status_env = statuses[0][1]
    assert status_env is not None
    assert status_env["HERDR_WORKSPACE_ID"] == "w2"
    assert "HC_TERMINAL_ID" not in status_env
    pane_list_envs = [env for argv, env in run_calls if argv[:3] == ["herdr", "pane", "list"]]
    assert pane_list_envs == [original]
    handle = adapter.publish(muted_snapshot)
    assert handle.reason == "muted"
    assert handle.wait() != 0
    assert adapter.focus_probe(snap(session="w1:p1", revision=8)) is False
    statuses = _status_calls(run_calls)
    assert len(statuses) == 2
    second_status_env = statuses[1][1]
    assert second_status_env is not None
    assert second_status_env["HERDR_WORKSPACE_ID"] == "w1"
    assert "HC_TERMINAL_ID" not in second_status_env
    pane_list_envs = [env for argv, env in run_calls if argv[:3] == ["herdr", "pane", "list"]]
    assert pane_list_envs == [original, original]
    assert configured == original
    assert (os.environ.get("HERDR_WORKSPACE_ID"), os.environ.get("HC_TERMINAL_ID")) == (
        environ_before
    )


def test_r1_status_env_copies_os_environ_only_when_unconfigured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w1")
    monkeypatch.setenv("HC_TERMINAL_ID", "term-os")
    monkeypatch.delenv("HD_NOTIFY", raising=False)
    panes = [away_pane("w1:p1", "w1"), away_pane("w2:p1", "w2")]
    run_calls = _install_real_runner_patches(monkeypatch, panes)
    adapter = DeliveryAdapter(enabled=True, route="auto", project="llstack", platform="linux")
    muted_snapshot = snap(session="w2:p1")
    assert adapter.focus_probe(muted_snapshot) is False
    statuses = _status_calls(run_calls)
    assert len(statuses) == 1
    status_env = statuses[0][1]
    assert status_env is not None
    assert status_env["HERDR_WORKSPACE_ID"] == "w2"
    assert "HC_TERMINAL_ID" not in status_env
    assert status_env.get("PATH") == os.environ.get("PATH")
    pane_list_envs = [env for argv, env in run_calls if argv[:3] == ["herdr", "pane", "list"]]
    assert pane_list_envs == [None]
    assert adapter.publish(muted_snapshot).reason == "muted"
    assert os.environ.get("HERDR_WORKSPACE_ID") == "w1"
    assert os.environ.get("HC_TERMINAL_ID") == "term-os"


@pytest.mark.parametrize(
    "workspace_value",
    ["__missing__", "", "   ", None, 42, ["w2"]],
)
def test_r2_away_pane_without_valid_workspace_fails_closed_before_status(
    monkeypatch: pytest.MonkeyPatch, workspace_value: Any
) -> None:
    pane: dict[str, Any] = {"pane_id": "w2:p1", "focused": False}
    if workspace_value != "__missing__":
        pane["workspace_id"] = workspace_value
    run_calls = _install_real_runner_patches(monkeypatch, [pane])
    configured = {"HERDR_WORKSPACE_ID": "w1", "HC_TERMINAL_ID": "term-1"}
    adapter = DeliveryAdapter(
        enabled=True, route="auto", project="llstack", env=configured, platform="linux"
    )
    with pytest.raises(HdError):
        adapter.focus_probe(snap(session="w2:p1"))
    assert _status_calls(run_calls) == []
    assert len(run_calls) == 1
    assert run_calls[0][0][:3] == ["herdr", "pane", "list"]
    assert adapter.publish(snap(session="w2:p1")).reason == "not_prepared"
    assert configured == {"HERDR_WORKSPACE_ID": "w1", "HC_TERMINAL_ID": "term-1"}


def test_r2_plain_focused_hint_suppresses_without_commands() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HD_PI_FOOT_FOCUS": "focused"})
    snapshot = snap(session="lead-plain")
    assert adapter.focus_probe(snapshot) is True
    assert runner.run_calls == []
    assert runner.launch_calls == []
    assert adapter.publish(snapshot).reason == "not_prepared"
    assert runner.launch_calls == []


def test_r2_plain_away_hint_prepares_os_single_use() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HD_PI_FOOT_FOCUS": "away"})
    snapshot = snap(session="lead-plain", pr=128)
    assert adapter.focus_probe(snapshot) is False
    assert runner.run_calls == []
    handle = adapter.publish(snapshot)
    assert handle.wait() == 0
    assert runner.launch_calls == [
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "llstack · Done · PR #128"]
    ]
    second = adapter.publish(snapshot)
    assert second.wait() != 0
    assert second.reason == "not_prepared"
    assert len(runner.launch_calls) == 1


@pytest.mark.parametrize("hint", ["unknown", "bogus", "", "Focused", "away ", "AWAY"])
def test_r2_plain_unknown_or_invalid_hint_fails_closed(hint: str) -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, env={"HD_PI_FOOT_FOCUS": hint})
    snapshot = snap(session="lead-plain")
    with pytest.raises(HdError, match="ambiguous"):
        adapter.focus_probe(snapshot)
    assert runner.run_calls == []
    assert runner.launch_calls == []
    assert adapter.publish(snapshot).reason == "not_prepared"


def test_r2_plain_away_forced_sheprd_unavailable_no_launch() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, route="sheprd", env={"HD_PI_FOOT_FOCUS": "away"})
    snapshot = snap(session="lead-plain")
    assert adapter.focus_probe(snapshot) is False
    assert runner.run_calls == []
    handle = adapter.publish(snapshot)
    assert handle.wait() != 0
    assert handle.reason == "sheprd_unavailable"
    assert runner.launch_calls == []
    assert runner.launches_matching("notify-send") == []


def _helper_invocations(runner: FakeRunner) -> list[list[str]]:
    return [
        call
        for call in runner.launch_calls
        if any(str(item).endswith("omarchy.py") for item in call)
    ]


def test_r1_plain_omarchy_opt_in_away_question_uses_sibling_helper_once() -> None:
    runner = FakeRunner(platform_handler())
    adapter = make_adapter(runner, plain_omarchy=True, env={"HD_PI_FOOT_FOCUS": "away"})
    snapshot = snap(
        session="lead-plain",
        phase="needs_decision",
        attention_id="att-1",
        attention_unresolved=True,
        pr=128,
    )
    assert adapter.focus_probe(snapshot) is False
    assert runner.run_calls == []
    handle = adapter.publish(snapshot)
    assert handle.wait() == 0
    helper = str(Path(delivery.__file__).with_name("omarchy.py").resolve())
    assert runner.launch_calls == [
        [
            sys.executable,
            "-I",
            helper,
            "notify-send",
            "-a",
            "hd",
            "-u",
            "critical",
            "Needs decision",
            "llstack · Needs decision · PR #128",
        ]
    ]
    second = adapter.publish(snapshot)
    assert second.wait() != 0
    assert second.reason == "not_prepared"
    assert len(runner.launch_calls) == 1
    assert len(_helper_invocations(runner)) == 1


def test_r1_plain_omarchy_never_used_for_forced_sheprd_muted_or_herdr() -> None:
    forced_runner = FakeRunner(platform_handler())
    forced = make_adapter(
        forced_runner,
        route="sheprd",
        plain_omarchy=True,
        env={"HD_PI_FOOT_FOCUS": "away"},
    )
    snapshot = snap(session="lead-plain")
    assert forced.focus_probe(snapshot) is False
    handle = forced.publish(snapshot)
    assert handle.wait() != 0
    assert handle.reason == "sheprd_unavailable"
    assert forced_runner.launch_calls == []
    assert _helper_invocations(forced_runner) == []

    muted_runner = FakeRunner(platform_handler())
    muted = make_adapter(
        muted_runner,
        plain_omarchy=True,
        env={"HD_PI_FOOT_FOCUS": "away", "HD_NOTIFY": "off"},
    )
    assert muted.focus_probe(snapshot) is False
    assert muted.publish(snapshot).reason == "muted"
    assert muted_runner.launch_calls == []
    assert muted_runner.run_calls == []
    assert _helper_invocations(muted_runner) == []

    disabled_runner = FakeRunner(platform_handler())
    disabled = DeliveryAdapter(
        runner=disabled_runner,
        env={"HD_PI_FOOT_FOCUS": "away"},
        platform="linux",
        project="llstack",
        plain_omarchy=True,
    )
    assert disabled.focus_probe(snapshot) is False
    assert disabled.publish(snapshot).reason == "disabled"
    assert disabled_runner.launch_calls == []
    assert _helper_invocations(disabled_runner) == []

    herdr_runner = FakeRunner(platform_handler())
    herdr = make_adapter(
        herdr_runner,
        route="os",
        plain_omarchy=True,
        env={
            "HD_PI_FOOT_FOCUS": "away",
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "wA:pA",
        },
    )
    herdr_snapshot = snap(session="wA:pA", pr=128)
    assert herdr.focus_probe(herdr_snapshot) is False
    assert herdr.publish(herdr_snapshot).wait() == 0
    assert herdr_runner.launch_calls == [
        ["notify-send", "-a", "hd", "-u", "normal", "Done", "llstack · Done · PR #128"]
    ]
    assert _helper_invocations(herdr_runner) == []


@pytest.mark.parametrize(
    "extra_env",
    [
        {"HERDR_ENV": "1", "HERDR_PANE_ID": "wA:pA"},
        {"HERDR_PANE_ID": "wA:pA"},
        {"HERDR_ENV": "1"},
    ],
)
def test_r2_inside_herdr_away_hint_uses_real_probe_focused_suppressed(
    extra_env: dict[str, str],
) -> None:
    panes = [{"pane_id": "wA:pA", "focused": True, "workspace_id": "wA"}]
    workspaces = [{"workspace_id": "wA", "focused": True}]
    windows = [{"id": 1, "active": True, "workspace": "wA"}]
    runner = FakeRunner(platform_handler(panes, workspaces, windows))
    env = dict(extra_env)
    env["HD_PI_FOOT_FOCUS"] = "away"
    adapter = make_adapter(runner, env=env)
    assert adapter.focus_probe(snap(session="wA:pA")) is True
    assert runner.run_calls != []
    assert runner.launches_matching("notify-send") == []
    assert adapter.publish(snap(session="wA:pA")).reason == "not_prepared"


def test_r2_disabled_and_muted_factory_with_plain_hint_stay_inactive() -> None:
    assert delivery.create_delivery_adapter(env={"HD_PI_FOOT_FOCUS": "away"}).enabled is False
    runner = FakeRunner(platform_handler())
    disabled = DeliveryAdapter(
        runner=runner,
        env={"HD_PI_FOOT_FOCUS": "away"},
        platform="linux",
        project="llstack",
    )
    assert disabled.focus_probe(snap(session="lead-plain")) is False
    assert disabled.publish(snap(session="lead-plain")).reason == "disabled"
    muted_runner = FakeRunner(platform_handler())
    muted = make_adapter(muted_runner, env={"HD_PI_FOOT_FOCUS": "away", "HD_NOTIFY": "off"})
    assert muted.focus_probe(snap(session="lead-plain")) is False
    assert muted.publish(snap(session="lead-plain")).reason == "muted"
    assert runner.run_calls == []
    assert runner.launch_calls == []
    assert muted_runner.run_calls == []
    assert muted_runner.launch_calls == []
