from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import types
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import HdEnv
from hdlib import notify
from hdlib.errors import HdError
from hdlib.herdr import HerdrClient


class FakeDelivery:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def publish(self, snapshot: dict[str, Any]) -> None:
        with self._lock:
            self.calls.append(snapshot)


class FakeClient:
    def __init__(self, alive_panes: set[str] | None = None) -> None:
        self.alive_panes = alive_panes or set()

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        if pane in self.alive_panes:
            return subprocess.CompletedProcess([], 0, stdout="{}", stderr="")
        return subprocess.CompletedProcess(
            [],
            1,
            stdout="",
            stderr=json.dumps({"error": {"code": "pane_not_found"}}),
        )

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.pane_get(target, timeout=timeout)


def standalone_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {"XDG_CACHE_HOME": str(tmp_path / "cache"), "HOME": str(tmp_path / "home")}
    env.update(extra)
    return env


def event(
    session: str,
    generation: int,
    event_id: str,
    source: str,
    kind: str,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "v": 1,
        "session": session,
        "generation": generation,
        "id": event_id,
        "source": source,
        "kind": kind,
        **extra,
    }


def run_hd(
    hd_env: HdEnv,
    *args: str,
    input_text: str | None = None,
    env: Mapping[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(hd_env.hd_path), *args],
        cwd=str(hd_env.repo),
        env=hd_env.child_env(env),
        input=input_text,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_r2_close_twice_late_progress_and_stale_old_return(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-a", HD_WORKER="1")
    dep_b = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-b", HD_WORKER="1")
    delivery = FakeDelivery()
    started = notify.start("lead-r2", env=env)
    assert started["generation"] == 1
    notify.emit(
        event(
            "lead-r2",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
        ),
        env=env,
    )
    notify.emit(
        event(
            "lead-r2",
            1,
            "reg-b",
            "lead",
            "progress",
            ask_id="b",
            phase="working",
            pane="dep-b",
        ),
        env=env,
    )
    notify.emit(
        event("lead-r2", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"),
        env=dep_a,
    )
    notify.emit(
        event("lead-r2", 1, "p-b", "delegate", "progress", ask_id="b", phase="working"),
        env=dep_b,
    )
    first_close = notify.emit(
        event("lead-r2", 1, "c-b-1", "delegate", "close", ask_id="b"), env=dep_b
    )
    second_close = notify.emit(
        event("lead-r2", 1, "c-b-2", "delegate", "close", ask_id="b"), env=dep_b
    )
    late = notify.emit(
        event("lead-r2", 1, "p-b-late", "delegate", "progress", ask_id="b", phase="working"),
        env=dep_b,
    )
    help_result = notify.emit(
        event("lead-r2", 1, "help-a", "delegate", "needs_decision", ask_id="a"),
        env=dep_a,
        delivery=delivery,
    )
    assert first_close["accepted"] is True
    assert second_close["accepted"] is True
    assert late["accepted"] is False
    assert late["reason"] == "closed_ask"
    assert help_result["snapshot"]["active_asks"] == ["a"]
    assert help_result["snapshot"]["attention_id"] is None
    assert help_result["snapshot"]["unread"] is False
    assert help_result["snapshot"]["phase"] == "working"
    assert delivery.calls == []

    revision_before = notify.status("lead-r2", env=env)["revision"]
    notify.start("lead-r2", env=env)
    delayed = notify.emit(
        event("lead-r2", 1, "old-return", "lead", "done"), env=env, delivery=delivery
    )
    after = notify.status("lead-r2", env=env)
    assert delayed["accepted"] is False
    assert delayed["reason"] == "stale_generation"
    assert after["generation"] == 2
    assert after["active_asks"] == ["a"]
    assert after["revision"] == revision_before + 1
    assert delivery.calls == []


def test_r3_pending_done_suppressed_then_one_attention_signal(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-a", HD_WORKER="1")
    delivery = FakeDelivery()
    notify.start("lead-r3", env=env)
    notify.emit(
        event(
            "lead-r3",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
        ),
        env=env,
    )
    notify.emit(
        event("lead-r3", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"),
        env=dep_a,
    )
    pending_done = notify.emit(
        event("lead-r3", 1, "done-pending", "lead", "done"), env=env, delivery=delivery
    )
    assert delivery.calls == []
    assert pending_done["snapshot"]["delivery_eligible"] is False
    assert pending_done["snapshot"]["unread"] is False

    first = notify.emit(
        event("lead-r3", 1, "need-1", "lead", "needs_decision", pr=42, reviewers=2),
        env=env,
        delivery=delivery,
    )
    attention = first["snapshot"]["attention_id"]
    assert attention == "att-0001"
    assert len(delivery.calls) == 1

    notify.emit(
        event("lead-r3", 1, "p-a2", "delegate", "progress", ask_id="a", phase="verifying"),
        env=dep_a,
        delivery=delivery,
    )
    notify.emit(event("lead-r3", 1, "visit-1", "lead", "visit"), env=env, delivery=delivery)
    midway = notify.status("lead-r3", env=env)
    assert midway["phase"] == "needs_decision"
    assert midway["unread"] is False
    notify.emit(event("lead-r3", 1, "wake-1", "lead", "wake"), env=env, delivery=delivery)
    current = notify.status("lead-r3", env=env)
    assert current["attention_id"] == attention
    assert current["visited"] is False
    assert len(delivery.calls) == 1

    notify.start("lead-r3", env=env)
    restated = notify.emit(
        event("lead-r3", 2, "need-2", "lead", "needs_decision", pr=43),
        env=env,
        delivery=delivery,
    )
    assert restated["snapshot"]["attention_id"] == attention
    assert len(delivery.calls) == 1

    reply = notify.emit(
        event("lead-r3", 2, "reply-1", "lead", "reply", attention_id=attention), env=env
    )
    assert reply["snapshot"]["attention_id"] is None
    again = notify.emit(
        event("lead-r3", 2, "need-3", "lead", "needs_decision"),
        env=env,
        delivery=delivery,
    )
    assert again["snapshot"]["attention_id"] == "att-0002"
    assert len(delivery.calls) == 2


def test_r3_done_after_close_then_visit_clears_unread(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-a", HD_WORKER="1")
    delivery = FakeDelivery()
    notify.start("lead-r3b", env=env)
    notify.emit(
        event(
            "lead-r3b",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
        ),
        env=env,
    )
    notify.emit(
        event("lead-r3b", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"),
        env=dep_a,
    )
    notify.emit(event("lead-r3b", 1, "c-a", "delegate", "close", ask_id="a"), env=dep_a)
    done = notify.emit(event("lead-r3b", 1, "done-1", "lead", "done"), env=env, delivery=delivery)
    assert done["snapshot"]["unread"] is True
    assert len(delivery.calls) == 1
    visited = notify.emit(event("lead-r3b", 1, "visit-1", "lead", "visit"), env=env)
    assert visited["snapshot"]["unread"] is False


def test_r5_concurrent_identical_and_replayed_returns_deliver_once(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-r5", env=env)
    payload = event("lead-r5", 1, "return-1", "lead", "done")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _index: notify.emit(payload, env=env, delivery=delivery), range(2))
        )
    replay = notify.emit(payload, env=env, delivery=delivery)
    assert sum(1 for result in results if result["accepted"]) == 1
    assert replay["accepted"] is False
    assert replay["reason"] == "duplicate"
    assert len(delivery.calls) == 1


def test_r5_newer_work_before_dispatch_supersedes_claim(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-r5b", env=env)

    def probe(_snapshot: dict[str, Any]) -> bool:
        notify.emit(event("lead-r5b", 1, "new-work", "lead", "progress", phase="working"), env=env)
        return False

    result = notify.emit(
        event("lead-r5b", 1, "need-1", "lead", "needs_decision"),
        env=env,
        delivery=delivery,
        focus_probe=probe,
    )
    assert result["superseded"] is True
    assert delivery.calls == []
    snapshot = notify.status("lead-r5b", env=env)
    assert snapshot["phase"] == "working"
    assert snapshot["attention_unresolved"] is True
    assert snapshot["delivery_eligible"] is False


def test_r5_restart_adopts_live_ask_and_only_its_old_close(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_live = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="p-live", HD_WORKER="1")
    dep_other = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="p-other", HD_WORKER="1")
    delivery = FakeDelivery()
    client = FakeClient({"p-live"})
    notify.start("lead-r5c", env=env)
    notify.emit(
        event(
            "lead-r5c",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="p-live",
        ),
        env=env,
    )
    notify.emit(
        event(
            "lead-r5c",
            1,
            "p-a",
            "delegate",
            "progress",
            ask_id="a",
            phase="working",
        ),
        env=dep_live,
    )
    notify.start("lead-r5c", env=env, client=cast(HerdrClient, client))
    suppressed = notify.emit(
        event("lead-r5c", 2, "done-1", "lead", "done"), env=env, delivery=delivery
    )
    assert suppressed["snapshot"]["active_asks"] == ["a"]
    assert suppressed["snapshot"]["delivery_eligible"] is False
    assert delivery.calls == []

    with pytest.raises(HdError, match="requires ask_id"):
        notify.emit(
            {
                "v": 1,
                "session": "lead-r5c",
                "generation": 1,
                "id": "close-by-name",
                "source": "delegate",
                "kind": "close",
                "name": "a",
            },
            env=dep_live,
        )
    assert notify.status("lead-r5c", env=env)["active_asks"] == ["a"]

    wrong_old_close = notify.emit(
        event("lead-r5c", 1, "close-old-wrong", "delegate", "close", ask_id="a"), env=dep_other
    )
    assert wrong_old_close["accepted"] is False
    assert wrong_old_close["reason"] == "origin_mismatch"
    assert notify.status("lead-r5c", env=env)["active_asks"] == ["a"]
    old_close = notify.emit(
        event("lead-r5c", 1, "close-old", "delegate", "close", ask_id="a"), env=dep_live
    )
    assert old_close["accepted"] is True
    assert old_close["snapshot"]["active_asks"] == []
    done = notify.emit(event("lead-r5c", 2, "done-2", "lead", "done"), env=env, delivery=delivery)
    assert done["delivered"] is True
    assert len(delivery.calls) == 1


def test_r5_dead_ask_reconciled_but_old_live_ask_retained(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_dead = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="p-dead", HD_WORKER="1")
    dep_live = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="p-live", HD_WORKER="1")
    client = FakeClient({"p-live"})
    notify.start("lead-r5d", env=env)
    notify.emit(
        event(
            "lead-r5d",
            1,
            "reg-dead",
            "lead",
            "progress",
            ask_id="dead",
            phase="working",
            pane="p-dead",
        ),
        env=env,
    )
    notify.emit(
        event(
            "lead-r5d",
            1,
            "reg-live",
            "lead",
            "progress",
            ask_id="live",
            phase="working",
            pane="p-live",
        ),
        env=env,
    )
    notify.emit(
        event(
            "lead-r5d",
            1,
            "p-dead",
            "delegate",
            "progress",
            ask_id="dead",
            phase="working",
            age_s=3900,
        ),
        env=dep_dead,
    )
    notify.emit(
        event(
            "lead-r5d",
            1,
            "p-live",
            "delegate",
            "progress",
            ask_id="live",
            phase="working",
            age_s=3900,
        ),
        env=dep_live,
    )
    restarted = notify.start("lead-r5d", env=env, client=cast(HerdrClient, client))
    assert restarted["snapshot"]["active_asks"] == ["live"]


def test_r4_muted_python_emit_records_without_external_delivery(tmp_path: Path) -> None:
    env = standalone_env(tmp_path, HD_NOTIFY="off")
    delivery = FakeDelivery()
    notify.start("lead-muted", env=env)
    result = notify.emit(
        event("lead-muted", 1, "need-1", "lead", "needs_decision"),
        env=env,
        delivery=delivery,
    )
    assert delivery.calls == []
    assert result["snapshot"]["delivery_eligible"] is True
    assert notify.status("lead-muted", env=env)["attention_unresolved"] is True


def test_lazy_delivery_module_is_used_when_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    module = types.SimpleNamespace(publish=delivery.publish)
    monkeypatch.setitem(sys.modules, "hdlib.delivery", module)
    notify.start("lead-lazy", env=env)
    notify.emit(event("lead-lazy", 1, "need-1", "lead", "needs_decision"), env=env)
    assert len(delivery.calls) == 1


def test_regression_sentinel_free_text_absent_from_disk_status_and_publish(
    tmp_path: Path,
) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-safe", env=env)
    notify.emit(
        event(
            "lead-safe",
            1,
            "need-1",
            "lead",
            "needs_decision",
            pr=42,
            reviewers=2,
            detail="SENTINEL-DETAIL",
            error="SENTINEL-ERROR",
            token="SENTINEL-TOKEN",
        ),
        env=env,
        delivery=delivery,
    )
    assert len(delivery.calls) == 1
    assert delivery.calls[0]["pr"] == 42
    assert delivery.calls[0]["reviewers"] == 2
    disk = notify._snapshot_path("lead-safe", env).read_text(encoding="utf-8")  # noqa: SLF001
    for sentinel in ("SENTINEL-DETAIL", "SENTINEL-ERROR", "SENTINEL-TOKEN"):
        assert sentinel not in disk
        assert sentinel not in json.dumps(delivery.calls[0])
        assert sentinel not in json.dumps(notify.status("lead-safe", env=env))
    with pytest.raises(HdError, match="invalid pr"):
        notify.emit(event("lead-safe", 1, "bad-pr", "lead", "progress", pr=0), env=env)


def test_sequence_reset_reuses_event_id_in_new_generation(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-a", HD_WORKER="1")
    dep_b = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-b", HD_WORKER="1")
    notify.start("lead-seq", env=env)
    notify.emit(
        event(
            "lead-seq",
            1,
            "evt-1",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
        ),
        env=env,
    )
    first = notify.emit(
        event("lead-seq", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"),
        env=dep_a,
    )
    notify.start("lead-seq", env=env)
    notify.emit(
        event(
            "lead-seq",
            2,
            "evt-1",
            "lead",
            "progress",
            ask_id="b",
            phase="working",
            pane="dep-b",
        ),
        env=env,
    )
    second = notify.emit(
        event("lead-seq", 2, "p-b", "delegate", "progress", ask_id="b", phase="working"),
        env=dep_b,
    )
    assert first["accepted"] is True
    assert second["accepted"] is True


def test_traversal_session_rejected_without_writing(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    with pytest.raises(HdError, match="invalid session"):
        notify.emit(event("../evil", 1, "evt-1", "lead", "progress"), env=env)
    assert not (tmp_path / "evil.json").exists()
    assert notify.snapshots(env) == []


def test_r4_two_standalone_sessions_cli_status_all(hd_env: HdEnv) -> None:
    overrides: dict[str, str | None] = {
        "HERDR_ENV": None,
        "HERDR_PANE_ID": None,
        "HD_NOTIFY": "off",
    }
    for session in ("standalone-a", "standalone-b"):
        payload = json.dumps(
            {
                "v": 1,
                "session": session,
                "id": f"start-{session}",
                "source": "lead",
                "kind": "start",
            }
        )
        notified = run_hd(hd_env, "notify", input_text=payload, env=overrides)
        assert notified.returncode == 0, notified.stderr
    calls_before = len(hd_env.calls())
    listed = run_hd(hd_env, "status", "--all", "--json", env=overrides)
    assert listed.returncode == 0, listed.stderr
    records = json.loads(listed.stdout)
    assert {record["session"] for record in records} == {"standalone-a", "standalone-b"}
    assert len(records) == 2
    assert len(hd_env.calls()) == calls_before


def test_r4_cli_traversal_rejected_without_writing(hd_env: HdEnv) -> None:
    payload = json.dumps(
        {
            "v": 1,
            "session": "../evil",
            "generation": 1,
            "id": "evt-1",
            "source": "lead",
            "kind": "progress",
        }
    )
    result = run_hd(hd_env, "notify", input_text=payload)
    assert result.returncode == 1
    assert "invalid session" in result.stdout + result.stderr
    assert not (hd_env.cache / "evil.json").exists()
    notify_root = hd_env.cache / "herdr-delegate" / "notify"
    assert not notify_root.exists() or list(notify_root.glob("*.json")) == []


def test_cli_inside_herdr_binds_lead_session_to_pane(hd_env: HdEnv) -> None:
    wrong = json.dumps(
        {
            "v": 1,
            "session": "someone-else",
            "generation": 1,
            "id": "evt-1",
            "source": "lead",
            "kind": "progress",
        }
    )
    refused = run_hd(hd_env, "notify", input_text=wrong)
    assert refused.returncode == 1
    assert "does not bind" in refused.stdout + refused.stderr

    started = run_hd(
        hd_env,
        "notify",
        input_text=json.dumps(
            {"v": 1, "session": "test:p0", "id": "start-1", "source": "lead", "kind": "start"}
        ),
    )
    assert started.returncode == 0, started.stderr
    listed = run_hd(hd_env, "status", "--json")
    assert listed.returncode == 0, listed.stderr
    record = json.loads(listed.stdout)
    assert record["session"] == "test:p0"
    assert record["generation"] == 1


def test_cli_outside_herdr_ls_still_refused(hd_env: HdEnv) -> None:
    result = hd_env.hd("ls", env={"HERDR_ENV": None})
    assert result.returncode == 1
    assert "not inside Herdr" in result.output


def test_regression_delegate_question_pending_done_then_close_is_silent(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-a", HD_WORKER="1")
    delivery = FakeDelivery()
    notify.start("lead-r6", env=env)
    notify.emit(
        event(
            "lead-r6",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
        ),
        env=env,
    )
    notify.emit(
        event("lead-r6", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"),
        env=dep_a,
    )
    notify.emit(
        event("lead-r6", 1, "q-a", "delegate", "needs_decision", ask_id="a"),
        env=dep_a,
        delivery=delivery,
    )
    notify.emit(event("lead-r6", 1, "done-pending", "lead", "done"), env=env, delivery=delivery)
    notify.emit(event("lead-r6", 1, "c-a", "delegate", "close", ask_id="a"), env=dep_a)
    snapshot = notify.status("lead-r6", env=env)
    assert snapshot["active_asks"] == []
    assert snapshot["unread"] is False
    assert snapshot["attention_id"] is None
    assert snapshot["delivery_eligible"] is False
    assert delivery.calls == []


def test_regression_lead_blocked_then_done_then_request_one_signal_until_reply(
    tmp_path: Path,
) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-r6b", env=env)
    blocked = notify.emit(
        event("lead-r6b", 1, "blocked-1", "lead", "blocked"), env=env, delivery=delivery
    )
    attention = blocked["snapshot"]["attention_id"]
    assert attention == "att-0001"
    assert len(delivery.calls) == 1
    done = notify.emit(event("lead-r6b", 1, "done-1", "lead", "done"), env=env, delivery=delivery)
    assert done["snapshot"]["attention_id"] == attention
    assert done["snapshot"]["phase"] == "blocked"
    assert len(delivery.calls) == 1
    notify.emit(
        event("lead-r6b", 1, "need-2", "lead", "needs_decision"), env=env, delivery=delivery
    )
    assert len(delivery.calls) == 1
    notify.emit(event("lead-r6b", 1, "reply-1", "lead", "reply", attention_id=attention), env=env)
    assert notify.status("lead-r6b", env=env)["attention_id"] is None


def test_regression_old_unknown_ask_id_with_reused_name_does_not_close(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    dep_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-a", HD_WORKER="1")
    notify.start("lead-r6c", env=env)
    notify.emit(
        event(
            "lead-r6c",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
        ),
        env=env,
    )
    notify.emit(
        event("lead-r6c", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"),
        env=dep_a,
    )
    unknown = notify.emit(
        event("lead-r6c", 1, "c-x", "delegate", "close", ask_id="unknown", name="a"), env=dep_a
    )
    assert unknown["accepted"] is False
    assert unknown["reason"] == "unregistered_ask"
    assert notify.status("lead-r6c", env=env)["active_asks"] == ["a"]
    with pytest.raises(HdError, match="requires ask_id"):
        notify.emit(
            {
                "v": 1,
                "session": "lead-r6c",
                "generation": 1,
                "id": "c-name",
                "source": "delegate",
                "kind": "close",
                "name": "a",
            },
            env=dep_a,
        )
    still = notify.emit(
        event("lead-r6c", 1, "p-a2", "delegate", "progress", ask_id="a", phase="verifying"),
        env=dep_a,
    )
    assert still["accepted"] is True


def test_regression_worker_spoof_cross_pane_start_and_origin_mismatch(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    with pytest.raises(HdError, match="delegate kind not allowed"):
        notify.emit(
            {"v": 1, "session": "lead-x", "id": "s1", "source": "delegate", "kind": "start"},
            env=env,
        )
    with pytest.raises(HdError, match="HD_WORKER"):
        notify.emit(
            event("lead-x", 1, "e1", "lead", "progress"),
            env=standalone_env(tmp_path, HD_WORKER="1"),
        )
    lead_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="lead-pane")
    notify.start("lead-pane", env=lead_env)
    notify.emit(
        event(
            "lead-pane",
            1,
            "lead-register-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-1",
        ),
        env=lead_env,
    )
    dep1 = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-1")
    dep2 = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-2")
    first = notify.emit(
        event("lead-pane", 1, "p-a", "delegate", "progress", ask_id="a", phase="working"), env=dep1
    )
    assert first["accepted"] is True
    second = notify.emit(
        event("lead-pane", 1, "p-a2", "delegate", "progress", ask_id="a", phase="working"), env=dep2
    )
    assert second["accepted"] is False
    assert second["reason"] == "origin_mismatch"
    assert notify.status("lead-pane", env=lead_env)["active_asks"] == ["a"]


def test_regression_replay_prior_start_and_generationless_update_rejected(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    with pytest.raises(HdError, match="not started"):
        notify.emit(event("lead-r6d", 1, "p-a", "delegate", "progress", ask_id="a"), env=env)
    notify.start("lead-r6d", env=env, event_id="s1")
    notify.start("lead-r6d", env=env, event_id="s2")
    replay = notify.emit(
        {"v": 1, "session": "lead-r6d", "id": "s1", "source": "lead", "kind": "start"}, env=env
    )
    assert replay["accepted"] is False
    assert replay["reason"] == "duplicate"
    assert replay["generation"] == 2
    with pytest.raises(HdError, match="generation is required"):
        notify.emit(
            {"v": 1, "session": "lead-r6d", "id": "p-x", "source": "lead", "kind": "progress"},
            env=env,
        )


def test_regression_focused_done_is_read_not_delivered(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-r7focus", env=env)
    result = notify.emit(
        event("lead-r7focus", 1, "done-1", "lead", "done"),
        env=env,
        delivery=delivery,
        focus_probe=lambda _s: True,
    )
    assert result["reason"] == "focused"
    assert delivery.calls == []
    assert result["snapshot"]["unread"] is False
    assert result["snapshot"]["delivery_attempts"] == 0


def test_regression_superseded_during_wait_records_attempt_without_receipt(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)

    class WaitDelivery:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def publish(self, snapshot: dict[str, Any]) -> Any:
            self.calls.append(snapshot)
            outer = self

            class Handle:
                def wait(self) -> None:
                    notify.emit(
                        event("lead-r7wait", 1, "new-work", "lead", "progress", phase="working"),
                        env=env,
                    )
                    _ = outer

            return Handle()

    delivery = WaitDelivery()
    notify.start("lead-r7wait", env=env)
    result = notify.emit(
        event("lead-r7wait", 1, "need-1", "lead", "needs_decision"), env=env, delivery=delivery
    )
    assert result["superseded"] is True
    assert result["delivered"] is False
    assert result["delivery_attempted"] is True
    assert len(delivery.calls) == 1
    assert notify.status("lead-r7wait", env=env)["delivery_attempts"] == 1
    notify.emit(
        event("lead-r7wait", 1, "need-2", "lead", "needs_decision"), env=env, delivery=delivery
    )
    assert len(delivery.calls) == 1


def test_regression_probe_error_preserves_newer_claim(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-r7probe", env=env)
    release_inner = threading.Event()
    results: dict[str, Any] = {}

    def inner_probe(_snapshot: dict[str, Any]) -> bool:
        release_inner.wait(10)
        return False

    def inner() -> None:
        results["inner"] = notify.emit(
            event("lead-r7probe", 1, "inner-need", "lead", "needs_decision"),
            env=env,
            delivery=delivery,
            focus_probe=inner_probe,
        )

    thread = threading.Thread(target=inner, daemon=True)

    def outer_probe(_snapshot: dict[str, Any]) -> bool:
        thread.start()
        path = notify._snapshot_path("lead-r7probe", env)  # noqa: SLF001
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            claim = data.get("delivery", {}).get("claim")
            if isinstance(claim, dict) and claim.get("event_id") == "inner-need":
                break
            time.sleep(0.01)
        raise RuntimeError("probe boom")

    try:
        outer = notify.emit(
            event("lead-r7probe", 1, "outer-need", "lead", "needs_decision"),
            env=env,
            delivery=delivery,
            focus_probe=outer_probe,
        )
    finally:
        release_inner.set()
        thread.join(15)
    assert outer["reason"] == "focus_probe_failed"
    assert results["inner"]["delivered"] is True
    assert len(delivery.calls) == 1


def test_review_f1_foreign_delegate_registration_rejected(tmp_path: Path) -> None:
    lead_a = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="a")
    lead_b = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="b")
    notify.start("a", env=lead_a)
    notify.start("b", env=lead_b)
    foreign = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="a", HD_WORKER="1")
    cross = notify.emit(
        event("b", 1, "foreign-1", "delegate", "progress", ask_id="foreign", phase="working"),
        env=foreign,
    )
    assert cross["accepted"] is False
    assert cross["reason"] == "unregistered_ask"
    assert notify.status("b", env=lead_b)["active_asks"] == []
    cross_close = notify.emit(
        event("b", 1, "foreign-close", "delegate", "close", ask_id="foreign"), env=foreign
    )
    assert cross_close["accepted"] is False
    assert notify.status("b", env=lead_b)["active_asks"] == []
    notify.emit(
        event(
            "b",
            1,
            "lead-register-legit",
            "lead",
            "progress",
            ask_id="legit",
            phase="working",
            pane="dep-b",
        ),
        env=lead_b,
    )
    dep = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep-b", HD_WORKER="1")
    legit = notify.emit(
        event("b", 1, "legit-1", "delegate", "progress", ask_id="legit", phase="working"),
        env=dep,
    )
    assert legit["accepted"] is True
    hijack = notify.emit(
        event("b", 1, "hijack-1", "delegate", "close", ask_id="legit"), env=foreign
    )
    assert hijack["accepted"] is False
    assert hijack["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_b)["active_asks"] == ["legit"]
    notify.emit(event("b", 1, "legit-close", "delegate", "close", ask_id="legit"), env=dep)
    delivery = FakeDelivery()
    done = notify.emit(event("b", 1, "done-b", "lead", "done"), env=lead_b, delivery=delivery)
    assert done["delivered"] is True
    assert done["snapshot"]["active_asks"] == []
    assert len(delivery.calls) == 1


def test_review_f2_reload_preserves_unread_until_visit(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    notify.start("lead-f2", env=env)
    done = notify.emit(event("lead-f2", 1, "done-1", "lead", "done"), env=env)
    assert done["snapshot"]["unread"] is True
    restarted = notify.start("lead-f2", env=env)
    assert restarted["generation"] == 2
    assert restarted["snapshot"]["unread"] is True
    assert notify.status("lead-f2", env=env)["unread"] is True
    visited = notify.emit(event("lead-f2", 2, "visit-1", "lead", "visit"), env=env)
    assert visited["snapshot"]["unread"] is False


def test_review_f3_done_after_focused_block_is_silent(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-f3", env=env)
    blocked = notify.emit(
        event("lead-f3", 1, "blocked-1", "lead", "blocked"),
        env=env,
        delivery=delivery,
        focus_probe=lambda _s: True,
    )
    attention = blocked["snapshot"]["attention_id"]
    assert attention == "att-0001"
    assert blocked["reason"] == "focused"
    assert delivery.calls == []
    done = notify.emit(
        event("lead-f3", 1, "done-1", "lead", "done"),
        env=env,
        delivery=delivery,
        focus_probe=lambda _s: False,
    )
    assert done["delivered"] is False
    assert delivery.calls == []
    assert done["snapshot"]["attention_id"] == attention
    assert done["snapshot"]["phase"] == "blocked"
    restated = notify.emit(
        event("lead-f3", 1, "need-again", "lead", "needs_decision"),
        env=env,
        delivery=delivery,
        focus_probe=lambda _s: False,
    )
    assert delivery.calls == []
    assert restated["snapshot"]["attention_id"] == attention
    notify.emit(event("lead-f3", 1, "reply-1", "lead", "reply", attention_id=attention), env=env)
    again = notify.emit(
        event("lead-f3", 1, "need-2", "lead", "needs_decision"), env=env, delivery=delivery
    )
    assert again["snapshot"]["attention_id"] == "att-0002"
    assert len(delivery.calls) == 1


def test_review_f4_supplied_attention_id_gets_distinct_next_period(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-f4", env=env)
    first = notify.emit(
        event("lead-f4", 1, "blocked-1", "lead", "blocked", attention_id="att-0001"),
        env=env,
        delivery=delivery,
    )
    assert first["snapshot"]["attention_id"] == "att-0001"
    assert len(delivery.calls) == 1
    notify.emit(event("lead-f4", 1, "reply-1", "lead", "reply", attention_id="att-0001"), env=env)
    second = notify.emit(
        event("lead-f4", 1, "need-1", "lead", "needs_decision"), env=env, delivery=delivery
    )
    assert second["snapshot"]["attention_id"] == "att-0002"
    assert len(delivery.calls) == 2
    notify.emit(event("lead-f4", 1, "reply-2", "lead", "reply", attention_id="att-0002"), env=env)
    third = notify.emit(
        event("lead-f4", 1, "blocked-2", "lead", "blocked", attention_id="att-0001"),
        env=env,
        delivery=delivery,
    )
    assert third["snapshot"]["attention_id"] == "att-0001"
    assert len(delivery.calls) == 3


def test_review_f5_nonzero_publisher_exit_not_delivered(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)

    class FailingDelivery:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def publish(self, snapshot: dict[str, Any]) -> subprocess.Popen[Any]:
            self.calls.append(snapshot)
            return subprocess.Popen(
                [sys.executable, "-c", "raise SystemExit(3)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )

    delivery = FailingDelivery()
    notify.start("lead-f5", env=env)
    payload = event("lead-f5", 1, "done-1", "lead", "done")
    result = notify.emit(payload, env=env, delivery=delivery)
    assert result["delivery_attempted"] is True
    assert result["delivered"] is False
    assert result["reason"] == "delivery_failed"
    assert len(delivery.calls) == 1
    assert notify.status("lead-f5", env=env)["delivery_attempts"] == 1
    replay = notify.emit(payload, env=env, delivery=delivery)
    assert replay["accepted"] is False
    assert len(delivery.calls) == 1


def test_review_f6_mute_does_not_change_focused_read(tmp_path: Path) -> None:
    muted_env = standalone_env(tmp_path, HD_NOTIFY="off")
    muted_delivery = FakeDelivery()
    notify.start("lead-f6-muted", env=muted_env)
    muted = notify.emit(
        event("lead-f6-muted", 1, "done-1", "lead", "done"),
        env=muted_env,
        delivery=muted_delivery,
        focus_probe=lambda _s: True,
    )
    assert muted["reason"] == "focused"
    assert muted["snapshot"]["unread"] is False
    assert muted_delivery.calls == []
    plain_env = standalone_env(tmp_path)
    plain_delivery = FakeDelivery()
    notify.start("lead-f6-plain", env=plain_env)
    plain = notify.emit(
        event("lead-f6-plain", 1, "done-1", "lead", "done"),
        env=plain_env,
        delivery=plain_delivery,
        focus_probe=lambda _s: True,
    )
    assert plain["snapshot"]["unread"] is False
    assert plain_delivery.calls == []
    away_env = standalone_env(tmp_path, HD_NOTIFY="off")
    away_delivery = FakeDelivery()
    notify.start("lead-f6-away", env=away_env)
    away = notify.emit(
        event("lead-f6-away", 1, "done-1", "lead", "done"),
        env=away_env,
        delivery=away_delivery,
        focus_probe=lambda _s: False,
    )
    assert away["snapshot"]["unread"] is True
    assert away["snapshot"]["delivery_eligible"] is True
    assert away_delivery.calls == []


def test_review_f7_replacement_lead_resets_pr_and_reviewers(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    delivery = FakeDelivery()
    notify.start("lead-f7", env=env)
    notify.emit(
        event("lead-f7", 1, "done-1", "lead", "done", pr=42, reviewers=3),
        env=env,
        delivery=delivery,
    )
    assert delivery.calls[0]["pr"] == 42
    assert delivery.calls[0]["reviewers"] == 3
    notify.start("lead-f7", env=env)
    cleared = notify.status("lead-f7", env=env)
    assert cleared["pr"] is None
    assert cleared["reviewers"] is None
    notify.emit(event("lead-f7", 2, "done-2", "lead", "done"), env=env, delivery=delivery)
    assert len(delivery.calls) == 2
    assert delivery.calls[1]["generation"] == 2
    assert delivery.calls[1]["pr"] is None
    assert delivery.calls[1]["reviewers"] is None


def test_review_f8_malformed_phase_raises_hderror(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    notify.start("lead-f8", env=env)
    for bad_phase in (["working"], False, 0, {"phase": "working"}):
        with pytest.raises(HdError, match="invalid phase"):
            notify.emit(
                event("lead-f8", 1, "bad-phase", "lead", "progress", phase=bad_phase), env=env
            )
    with pytest.raises(HdError, match="invalid phase"):
        notify.cmd_notify(
            json.dumps(
                {
                    "v": 1,
                    "session": "lead-f8",
                    "generation": 1,
                    "id": "bad-phase-cli",
                    "source": "lead",
                    "kind": "progress",
                    "phase": ["working"],
                }
            ),
            env=env,
        )
    bad_sources: tuple[Any, ...] = (False, 0, [])
    for bad_source in bad_sources:
        with pytest.raises(HdError, match="source"):
            notify.emit(
                {
                    "v": 1,
                    "session": "lead-f8",
                    "generation": 1,
                    "id": "bad-src",
                    "source": bad_source,
                    "kind": "progress",
                },
                env=env,
            )
    with pytest.raises(HdError, match="v must be 1"):
        notify.emit(
            {
                "v": False,
                "session": "lead-f8",
                "generation": 1,
                "id": "bad-v",
                "source": "lead",
                "kind": "progress",
            },
            env=env,
        )


def test_binding_r1_standalone_access_rejected_on_herdr_session(tmp_path: Path) -> None:
    lead_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="b")
    worker_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="dep1", HD_WORKER="1")
    standalone = standalone_env(tmp_path)
    notify.start("b", env=lead_env)
    notify.emit(
        event("b", 1, "reg-y", "lead", "progress", ask_id="y", phase="working", pane="dep1"),
        env=lead_env,
    )
    legit = notify.emit(
        event("b", 1, "worker-y", "delegate", "progress", ask_id="y", phase="working"),
        env=worker_env,
    )
    assert legit["accepted"] is True
    spoof_close = notify.emit(
        event("b", 1, "spoof-close-y", "delegate", "close", ask_id="y"), env=standalone
    )
    assert spoof_close["accepted"] is False
    assert spoof_close["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["active_asks"] == ["y"]
    spoof_create = notify.emit(
        event("b", 1, "spoof-create-z", "delegate", "progress", ask_id="z", phase="working"),
        env=standalone,
    )
    assert spoof_create["accepted"] is False
    assert spoof_create["reason"] == "unregistered_ask"
    assert notify.status("b", env=lead_env)["active_asks"] == ["y"]
    lead_spoof = notify.emit(
        event("b", 1, "spoof-lead-close-y", "lead", "close", ask_id="y"), env=standalone
    )
    assert lead_spoof["accepted"] is False
    assert lead_spoof["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["active_asks"] == ["y"]
    start_spoof = notify.start("b", env=standalone)
    assert start_spoof["accepted"] is False
    assert start_spoof["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["generation"] == 1
    lead_close = notify.emit(
        event("b", 1, "lead-close-y", "lead", "close", ask_id="y"), env=lead_env
    )
    assert lead_close["accepted"] is True
    assert lead_close["snapshot"]["active_asks"] == []


def test_binding_r1_standalone_unknown_delegate_progress_rejected(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    notify.start("lead-solo", env=env)
    first = notify.emit(
        event("lead-solo", 1, "first-q", "delegate", "progress", ask_id="q", phase="working"),
        env=env,
    )
    assert first["accepted"] is False
    assert first["reason"] == "unregistered_ask"
    assert notify.status("lead-solo", env=env)["active_asks"] == []
    lead = notify.emit(
        event(
            "lead-solo",
            1,
            "reg-q",
            "lead",
            "progress",
            ask_id="q",
            phase="working",
            pane="dep-q",
        ),
        env=env,
    )
    assert lead["accepted"] is True
    assert lead["snapshot"]["active_asks"] == ["q"]
    standalone_delegate = notify.emit(
        event("lead-solo", 1, "solo-q", "delegate", "progress", ask_id="q", phase="working"),
        env=env,
    )
    assert standalone_delegate["accepted"] is False
    assert standalone_delegate["reason"] == "origin_mismatch"
    assert notify.status("lead-solo", env=env)["active_asks"] == ["q"]


def test_binding_r2_unbound_ask_rejects_delegate_close(tmp_path: Path) -> None:
    lead_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="b")
    foreign_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="a", HD_WORKER="1")
    notify.start("b", env=lead_env)
    notify.emit(
        event(
            "b",
            1,
            "reg-x",
            "lead",
            "progress",
            ask_id="x",
            phase="working",
            target="worker-b",
        ),
        env=lead_env,
    )
    foreign_close = notify.emit(
        event("b", 1, "foreign-close-x", "delegate", "close", ask_id="x"), env=foreign_env
    )
    assert foreign_close["accepted"] is False
    assert foreign_close["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["active_asks"] == ["x"]
    foreign_progress = notify.emit(
        event("b", 1, "foreign-progress-x", "delegate", "progress", ask_id="x"), env=foreign_env
    )
    assert foreign_progress["accepted"] is False
    assert foreign_progress["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["active_asks"] == ["x"]
    lead_close = notify.emit(
        event("b", 1, "lead-close-x", "lead", "close", ask_id="x"), env=lead_env
    )
    assert lead_close["accepted"] is True
    assert lead_close["snapshot"]["active_asks"] == []


def test_binding_r3_lead_pane_change_and_delegate_rebind_rejected(tmp_path: Path) -> None:
    lead_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="b")
    old_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="old", HD_WORKER="1")
    new_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="new", HD_WORKER="1")
    evil_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="evil", HD_WORKER="1")
    notify.start("b", env=lead_env)
    notify.emit(
        event("b", 1, "reg-w", "lead", "progress", ask_id="w", phase="working", pane="old"),
        env=lead_env,
    )
    notify.emit(
        event("b", 1, "change-w", "lead", "progress", ask_id="w", phase="working", pane="new"),
        env=lead_env,
    )
    old_close = notify.emit(
        event("b", 1, "old-close-w", "delegate", "close", ask_id="w"), env=old_env
    )
    assert old_close["accepted"] is False
    assert old_close["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["active_asks"] == ["w"]
    rebind = notify.emit(
        event(
            "b",
            1,
            "rebind-w",
            "delegate",
            "progress",
            ask_id="w",
            phase="working",
            pane="evil",
            target="evil-target",
        ),
        env=new_env,
    )
    assert rebind["accepted"] is True
    evil_close = notify.emit(
        event("b", 1, "evil-close-w", "delegate", "close", ask_id="w"), env=evil_env
    )
    assert evil_close["accepted"] is False
    assert evil_close["reason"] == "origin_mismatch"
    assert notify.status("b", env=lead_env)["active_asks"] == ["w"]
    new_close = notify.emit(
        event("b", 1, "new-close-w", "delegate", "close", ask_id="w"), env=new_env
    )
    assert new_close["accepted"] is True
    assert new_close["snapshot"]["active_asks"] == []


def test_binding_old_lead_close(tmp_path: Path) -> None:
    lead_env = standalone_env(tmp_path, HERDR_ENV="1", HERDR_PANE_ID="b")
    notify.start("b", env=lead_env)
    notify.emit(
        event(
            "b",
            1,
            "reg-a",
            "lead",
            "progress",
            ask_id="a",
            phase="working",
            pane="dep-a",
            pr=42,
        ),
        env=lead_env,
    )
    notify.start("b", env=lead_env)
    adopted = notify.status("b", env=lead_env)
    assert adopted["generation"] == 2
    assert adopted["active_asks"] == ["a"]
    assert adopted["pr"] is None
    revision_before = adopted["revision"]
    unknown = notify.emit(
        event("b", 1, "old-lead-close-unknown", "lead", "close", ask_id="unknown", pr=999),
        env=lead_env,
    )
    assert unknown["accepted"] is False
    assert unknown["reason"] == "stale_generation"
    after_unknown = notify.status("b", env=lead_env)
    assert after_unknown["active_asks"] == ["a"]
    assert after_unknown["generation"] == 2
    assert after_unknown["revision"] == revision_before
    assert after_unknown["pr"] is None
    notify.start("b", env=lead_env)
    revision_before = notify.status("b", env=lead_env)["revision"]
    mismatched = notify.emit(
        event("b", 2, "old-lead-close-mismatch", "lead", "close", ask_id="a", pr=999, reviewers=9),
        env=lead_env,
    )
    assert mismatched["accepted"] is False
    assert mismatched["reason"] == "stale_generation"
    after_mismatched = notify.status("b", env=lead_env)
    assert after_mismatched["active_asks"] == ["a"]
    assert after_mismatched["generation"] == 3
    assert after_mismatched["revision"] == revision_before
    assert after_mismatched["pr"] is None
    old_close = notify.emit(
        event("b", 1, "old-lead-close-a", "lead", "close", ask_id="a", pr=999, reviewers=9),
        env=lead_env,
    )
    assert old_close["accepted"] is True
    assert old_close["generation"] == 3
    assert old_close["snapshot"]["active_asks"] == []
    after = notify.status("b", env=lead_env)
    assert after["generation"] == 3
    assert after["phase"] == "idle"
    assert after["pr"] is None
    assert after["reviewers"] is None
    assert after["active_asks"] == []


def test_r1_new_unread_resets_visited_after_visit(tmp_path: Path) -> None:
    env = standalone_env(tmp_path)
    notify.start("lead-visited", env=env)

    def visit(event_id: str) -> dict[str, Any]:
        return notify.emit(event("lead-visited", 1, event_id, "lead", "visit"), env=env)

    def assert_visited_unread(visited: bool, unread: bool) -> dict[str, Any]:
        snapshot = notify.status("lead-visited", env=env)
        assert isinstance(snapshot, dict)
        assert snapshot["visited"] is visited
        assert snapshot["unread"] is unread
        return snapshot

    visited = visit("visit-1")
    assert visited["snapshot"]["visited"] is True
    assert visited["snapshot"]["unread"] is False
    assert_visited_unread(True, False)

    done = event("lead-visited", 1, "done-1", "lead", "done")
    result = notify.emit(done, env=env)
    assert result["snapshot"]["visited"] is False
    assert result["snapshot"]["unread"] is True
    assert_visited_unread(False, True)
    visited = visit("visit-2")
    assert visited["snapshot"]["visited"] is True
    assert visited["snapshot"]["unread"] is False
    duplicate = notify.emit(done, env=env)
    assert duplicate["accepted"] is False
    assert duplicate["reason"] == "duplicate"
    assert_visited_unread(True, False)

    need = event("lead-visited", 1, "need-1", "lead", "needs_decision")
    result = notify.emit(need, env=env)
    attention = result["snapshot"]["attention_id"]
    assert attention == "att-0001"
    assert result["snapshot"]["visited"] is False
    assert result["snapshot"]["unread"] is True
    assert_visited_unread(False, True)
    visit("visit-3")
    assert_visited_unread(True, False)
    duplicate = notify.emit(need, env=env)
    assert duplicate["accepted"] is False
    assert duplicate["reason"] == "duplicate"
    snapshot = assert_visited_unread(True, False)
    assert snapshot["attention_id"] == attention

    blocked = event("lead-visited", 1, "blocked-1", "lead", "blocked")
    result = notify.emit(blocked, env=env)
    assert result["snapshot"]["attention_id"] == attention
    assert result["snapshot"]["visited"] is False
    assert result["snapshot"]["unread"] is True
    assert_visited_unread(False, True)
    visit("visit-4")
    assert_visited_unread(True, False)
    duplicate = notify.emit(blocked, env=env)
    assert duplicate["accepted"] is False
    assert duplicate["reason"] == "duplicate"
    snapshot = assert_visited_unread(True, False)
    assert snapshot["attention_id"] == attention

    ignored = notify.emit(event("lead-visited", 1, "done-ignored", "lead", "done"), env=env)
    assert ignored["snapshot"]["visited"] is True
    assert ignored["snapshot"]["unread"] is False
    assert ignored["snapshot"]["attention_id"] == attention
    assert ignored["snapshot"]["phase"] == "blocked"
    snapshot = assert_visited_unread(True, False)
    assert snapshot["attention_id"] == attention
    assert snapshot["phase"] == "blocked"
