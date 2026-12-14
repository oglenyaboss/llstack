from __future__ import annotations

import json
import shutil
import signal
import subprocess
import threading
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import hdlib.ask as ask
import hdlib.env as hd_env
import hdlib.notify as notify
import hdlib.spawn as spawn
import hdlib.state as state
import hdlib.verify as verify
import hdlib.wait as wait
import pytest
from conftest import HdEnv
from hdlib.errors import HdError
from hdlib.herdr import AgentWaitHandle, HerdrClient
from hdlib.zcode_iface import NullZCodeAdapter, ZCodeAdapter

SESSION = "test:p0"


def completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


@dataclass(frozen=True)
class Paths:
    tmp: Path
    home: Path
    cache: Path
    repo: Path
    config: Path
    sessions: Path
    run_dir: Path
    run_root: Path


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    cache = root / "cache"
    sessions = root / "sessions"
    sessions.mkdir()
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "src").mkdir()
    (repo / "src" / "a.txt").write_text("a\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
        capture_output=True,
    )
    config = root / "config.json"
    config.write_text(
        json.dumps({"default": {"harness": "pi", "model": "prov/m1"}}), encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config-home"))
    monkeypatch.setenv("HD_CONFIG", str(config))
    monkeypatch.setenv("HD_NOTIFY", "off")
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", SESSION)
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w1")
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.chdir(repo)
    return Paths(
        tmp=root,
        home=home,
        cache=cache,
        repo=repo,
        config=config,
        sessions=sessions,
        run_dir=cache / "herdr-delegate" / "test_p0",
        run_root=cache / "herdr-delegate",
    )


@pytest.fixture(autouse=True)
def fast_reply_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask, "REPLY_SETTLE_DELAYS_S", (0.0, 0.0))


@dataclass
class Agent:
    status: str = "idle"
    pane: str = "p1"
    session: Path = field(default_factory=Path)


class FakeHandle:
    def __init__(self, code: int) -> None:
        self.code = code
        self._poll: int | None = None

    def poll(self) -> int | None:
        return self._poll

    def wait(self, timeout: float | None = None) -> int:
        self._poll = self.code
        return self.code

    def terminate(self) -> None:
        self._poll = self.code

    def kill(self) -> None:
        self._poll = self.code

    def cancel(self, grace_s: float = 5.0) -> None:
        self._poll = self.code


class FakeHerdr:
    def __init__(self, session_dir: Path) -> None:
        self.session_dir = session_dir
        self.agents: dict[str, Agent] = {}
        self.sessions: dict[str, Path] = {}
        self.prompts: list[tuple[str, str, bool, int | None]] = []
        self.prompt_handler: Callable[[str, str, int], subprocess.CompletedProcess[str]] | None = (
            None
        )
        self.wait_rc = 0
        self.screens: dict[str, str] = {}
        self.pane_seq = 0

    def add_agent(self, name: str, *, status: str = "idle") -> Path:
        target = hd_env.target(name)
        session = self.session_dir / f"{target}.jsonl"
        session.write_text("", encoding="utf-8")
        self.sessions[name] = session
        self.pane_seq += 1
        self.agents[target] = Agent(status=status, pane=f"p{self.pane_seq}", session=session)
        return session

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        agent = self.agents.get(target)
        if agent is None:
            return completed(returncode=1, stderr=f"agent target {target} not found")
        payload = {
            "agent_status": agent.status,
            "pane_id": agent.pane,
            "agent_session": {"value": str(agent.session)},
        }
        return completed(json.dumps({"result": {"agent": payload}}))

    def agent_prompt(
        self,
        target: str,
        message: str,
        *,
        wait: bool = False,
        until: Sequence[str] | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.prompts.append((target, message, wait, timeout_ms))
        name = target.rsplit("-", 1)[0]
        if self.prompt_handler is not None:
            return self.prompt_handler(name, message, len(self.prompts))
        return completed()

    def agent_wait_handle(self, target: str, *, timeout_ms: int | None = None) -> AgentWaitHandle:
        return cast(AgentWaitHandle, FakeHandle(self.wait_rc))

    def agent_read(
        self,
        target: str,
        *,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return completed(self.screens.get(target, "SCREEN\n"))

    def pane_read(
        self, pane: str, *, source: str = "visible", timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return completed(self.screens.get(pane, "SCREEN\n"))

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return completed()

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return completed(returncode=1, stderr="pane not found")


@pytest.fixture
def fake(paths: Paths) -> FakeHerdr:
    return FakeHerdr(paths.sessions)


def client_of(fake: FakeHerdr) -> HerdrClient:
    return cast(HerdrClient, fake)


class EmitRecorder:
    def __init__(self, original: Callable[..., Any]) -> None:
        self.original = original
        self.events: list[dict[str, Any]] = []

    def __call__(
        self,
        raw: Mapping[str, Any],
        *,
        env: Mapping[str, str] | None = None,
        client: HerdrClient | None = None,
        delivery: Any = None,
        focus_probe: Any = None,
    ) -> Any:
        self.events.append(dict(raw))
        return self.original(
            raw, env=env, client=client, delivery=delivery, focus_probe=focus_probe
        )


@pytest.fixture
def recorder(monkeypatch: pytest.MonkeyPatch) -> EmitRecorder:
    record = EmitRecorder(notify.emit)
    monkeypatch.setattr(notify, "emit", record)
    return record


def setup_agent(
    paths: Paths,
    fake: FakeHerdr,
    name: str,
    *,
    role: str = "worker",
    model: str = "prov/m1",
    kind: str = "pi",
) -> Path:
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    state.write_role(name, role)
    state.write_slot(name, role)
    state.write_kind(name, kind)
    state.write_model(name, model)
    state.write_cwd(name, str(paths.repo))
    state.write_raw(name, "fallback", "[]\n")
    return fake.add_agent(name)


def append_turn(session: Path, text: str) -> None:
    record = {
        "type": "message",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": {"input": 1000, "cacheRead": 0, "cacheWrite": 0},
        },
    }
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def append_error(session: Path, message: str) -> None:
    record = {
        "type": "message",
        "message": {
            "role": "assistant",
            "stopReason": "error",
            "errorMessage": message,
        },
    }
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def ask_nowait(fake: FakeHerdr, name: str, brief: str = "Do it.") -> str:
    return ask.cmd_ask([name, brief, "--no-wait"], client_of(fake), NullZCodeAdapter())


def snapshot() -> dict[str, Any]:
    return cast(dict[str, Any], notify.status(SESSION))


def ask_id_of(name: str) -> str:
    return state.read(name, "notify-ask-id")


def phases_for(recorder: EmitRecorder, ask_id: str) -> list[str]:
    return [
        str(event.get("phase") or "")
        for event in recorder.events
        if event.get("kind") == "progress" and event.get("ask_id") == ask_id
    ]


def assert_phase_order(phases: list[str], expected: Sequence[str]) -> None:
    index = -1
    for phase in expected:
        assert phase in phases[index + 1 :], f"{phase!r} missing after {index} in {phases}"
        index = phases.index(phase, index + 1)


def assert_silent(recorder: EmitRecorder) -> None:
    snap = snapshot()
    assert snap["attention_id"] is None
    assert snap["delivery_attempts"] == 0
    assert snap["delivery_eligible"] is False or snap["active_asks"] == []
    kinds = {str(event.get("kind") or "") for event in recorder.events}
    assert kinds <= {"start", "progress", "close"}, kinds


def test_r1_two_reviewers_count_down_to_working(paths: Paths, fake: FakeHerdr) -> None:
    first_session = setup_agent(paths, fake, "r1", role="reviewer", model="prov/m1")
    second_session = setup_agent(paths, fake, "r2", role="reviewer", model="prov/m2")
    assert ask_nowait(fake, "r1", "Review it.") == "asked r1"
    assert ask_nowait(fake, "r2", "Review it.") == "asked r2"
    first_id, second_id = ask_id_of("r1"), ask_id_of("r2")
    assert first_id and second_id and first_id != second_id
    snap = snapshot()
    assert snap["generation"] == 1
    assert snap["active_asks"] == [first_id, second_id]
    assert [entry["phase"] for entry in snap["asks"]] == ["reviewing", "reviewing"]
    assert snap["phase"] == "reviewing"
    assert snap["delivery_attempts"] == 0
    assert snap["attention_id"] is None

    append_turn(first_session, "reviewed\nSTATUS: done")
    output = wait.cmd_wait(["r1"], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in output
    snap = snapshot()
    assert snap["active_asks"] == [second_id]
    assert snap["phase"] == "reviewing"
    assert snap["delivery_attempts"] == 0

    append_turn(second_session, "reviewed\nSTATUS: done")
    output = wait.cmd_wait(["r2"], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in output
    snap = snapshot()
    assert snap["active_asks"] == []
    assert snap["phase"] == "working"
    assert snap["delivery_attempts"] == 0
    assert snap["attention_id"] is None


def test_r1_batch_timeout_and_wait_any_update_counts(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_session = setup_agent(paths, fake, "wa", role="scout")
    second_session = setup_agent(paths, fake, "wb", role="scout")
    assert ask_nowait(fake, "wa") == "asked wa"
    assert ask_nowait(fake, "wb") == "asked wb"
    first_id, second_id = ask_id_of("wa"), ask_id_of("wb")

    fake.wait_rc = 1
    output = wait.cmd_wait(["wa", "wb", "--timeout", "1000"], client_of(fake), NullZCodeAdapter())
    assert output.count("STATUS: still_working") == 2
    snap = snapshot()
    assert snap["active_asks"] == [first_id, second_id]
    assert [entry["phase"] for entry in snap["asks"]] == ["waiting", "waiting"]
    assert snap["delivery_attempts"] == 0
    single = wait.cmd_wait(["wa", "--timeout", "1000"], client_of(fake), NullZCodeAdapter())
    assert "STATUS: still_working" in single
    assert snapshot()["active_asks"] == [first_id, second_id]
    assert snapshot()["asks"][0]["phase"] == "waiting"
    fake.wait_rc = 0

    append_turn(first_session, "did wa\nSTATUS: done")
    original_wait_state = wait._wait_state  # noqa: SLF001

    def wait_state(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any,
        cancelled: Any,
    ) -> str:
        if name == "wb":
            cancelled.wait(timeout=5)
            return "timeout"
        return "ready"

    monkeypatch.setattr(wait, "_wait_state", wait_state)
    try:
        output = wait.cmd_wait(["--any", "wa", "wb"], client_of(fake), NullZCodeAdapter())
    finally:
        monkeypatch.setattr(wait, "_wait_state", original_wait_state)
    assert "=== wa ===" in output
    assert "STATUS: done" in output
    assert output.rstrip().endswith("--- still_working: wb")
    snap = snapshot()
    assert snap["active_asks"] == [second_id]
    assert snap["asks"][0]["phase"] == "waiting"
    assert snap["delivery_attempts"] == 0

    append_turn(second_session, "did wb\nSTATUS: done")
    output = wait.cmd_wait(["wb"], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in output
    assert snapshot()["active_asks"] == []


def test_r2_check_failure_reworks_then_passes(
    paths: Paths, fake: FakeHerdr, recorder: EmitRecorder
) -> None:
    session = setup_agent(paths, fake, "w1")
    seen_at_autofix: list[str] = []

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 1:
            append_turn(session, "first try\nSTATUS: done")
        else:
            snap = snapshot()
            for entry in snap["asks"]:
                seen_at_autofix.append(str(entry["phase"]))
            (paths.repo / "fixed").touch()
            append_turn(session, "fixed\nSTATUS: done")
        return completed()

    fake.prompt_handler = handler
    output = ask.cmd_ask(
        ["w1", "Do it.\nCheck: `test -f fixed`"], client_of(fake), NullZCodeAdapter()
    )
    assert "--- autofix 1/2" in output
    assert "STATUS: done" in output
    assert "Do it." not in json.dumps(recorder.events)
    assert "test -f fixed" not in json.dumps(recorder.events)
    assert seen_at_autofix == ["reworking"]
    assert_phase_order(
        phases_for(recorder, ask_id_of("w1")),
        ["verifying", "reworking", "verifying", "working"],
    )
    snap = snapshot()
    assert snap["active_asks"] == []
    assert snap["phase"] == "working"
    assert_silent(recorder)


def test_r2_exhausted_provider_retry_returns_failure_to_lead_only(
    paths: Paths, fake: FakeHerdr, recorder: EmitRecorder
) -> None:
    session = setup_agent(paths, fake, "w2")

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        append_error(session, "provider overloaded")
        return completed()

    fake.prompt_handler = handler
    output = ask.cmd_ask(["w2", "Do it."], client_of(fake), NullZCodeAdapter())
    assert "STATUS: provider_error" in output
    assert "provider overloaded" in output
    assert "reworking" in phases_for(recorder, ask_id_of("w2"))
    snap = snapshot()
    assert snap["active_asks"] == []
    assert_silent(recorder)


def test_r3_blocked_ui_stays_open_stop_closes_and_needs_decision_is_silent(
    paths: Paths, fake: FakeHerdr, recorder: EmitRecorder
) -> None:
    blocked_session = setup_agent(paths, fake, "bw")
    _ = blocked_session
    assert ask_nowait(fake, "bw") == "asked bw"
    blocked_id = ask_id_of("bw")
    fake.agents[hd_env.target("bw")].status = "blocked"
    for _round in range(2):
        output = wait.cmd_wait(["bw"], client_of(fake), NullZCodeAdapter())
        assert "STATUS: blocked_ui" in output
        snap = snapshot()
        assert snap["active_asks"] == [blocked_id]
        assert snap["asks"][0]["phase"] == "blocked"
        assert snap["attention_id"] is None
        assert snap["delivery_attempts"] == 0
        assert not state.exists("bw", "ask-end")

    stopped = spawn.cmd_stop("bw", client=client_of(fake), zcode=NullZCodeAdapter())
    assert stopped.startswith("stopped bw")
    assert state.exists("bw", "ask-end")
    assert snapshot()["active_asks"] == []
    assert_silent(recorder)

    decision_session = setup_agent(paths, fake, "nw")

    def decision_handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        append_turn(decision_session, "which option?\nSTATUS: needs_decision")
        return completed()

    fake.prompt_handler = decision_handler
    output = ask.cmd_ask(["nw", "Decide."], client_of(fake), NullZCodeAdapter())
    assert "STATUS: needs_decision" in output
    assert "needs_decision" in phases_for(recorder, ask_id_of("nw"))
    snap = snapshot()
    assert snap["active_asks"] == []
    assert snap["attention_id"] is None
    assert snap["delivery_attempts"] == 0
    kinds = {str(event.get("kind") or "") for event in recorder.events}
    assert "needs_decision" not in kinds
    assert "blocked" not in kinds


def test_r3_startup_block_before_dispatch_creates_no_phantom_ask(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake, "sc0", role="scout", kind="codex")
    pane = fake.agents[hd_env.target("sc0")].pane
    fake.screens[pane] = "Trust this folder?\n"
    output = ask.cmd_ask(["sc0", "Read it."], client_of(fake), NullZCodeAdapter())
    assert "STATUS: blocked_ui" in output
    assert fake.prompts == []
    assert not state.exists("sc0", "ask-start")
    assert ask_id_of("sc0") == ""
    snap = snapshot()
    assert snap["active_asks"] == []
    assert snap["delivery_attempts"] == 0


def test_r3_cancellation_preserves_open_ask_without_attention(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch, recorder: EmitRecorder
) -> None:
    session = setup_agent(paths, fake, "cw")
    _ = session
    assert ask_nowait(fake, "cw") == "asked cw"
    pending_id = ask_id_of("cw")

    original_phase = wait._wait_phase  # noqa: SLF001

    def wait_phase(*args: Any, **kwargs: Any) -> Any:
        results = original_phase(*args, **kwargs)
        verify.note_cancellation(signal.SIGINT)
        return results

    monkeypatch.setattr(wait, "_wait_phase", wait_phase)
    with pytest.raises(SystemExit) as raised:
        wait.cmd_wait(["cw"], client_of(fake), NullZCodeAdapter())
    assert raised.value.code == 130
    assert not state.exists("cw", "ask-end")
    snap = snapshot()
    assert snap["active_asks"] == [pending_id]
    assert snap["attention_id"] is None
    assert snap["delivery_attempts"] == 0


def test_r4_failed_dispatch_preserves_sibling_and_reask_counts(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake, "b1", role="scout")
    setup_agent(paths, fake, "a1", role="scout")
    fail_a = [True]

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if name == "a1" and fail_a[0]:
            fail_a[0] = False
            return completed(returncode=1, stderr="dispatch boom")
        return completed()

    fake.prompt_handler = handler
    assert ask_nowait(fake, "b1") == "asked b1"
    sibling_id = ask_id_of("b1")
    with pytest.raises(HdError, match="dispatch boom"):
        ask.cmd_ask(["a1", "Do it.", "--no-wait"], client_of(fake), NullZCodeAdapter())
    old_a_id = ask_id_of("a1")
    assert old_a_id
    snap = snapshot()
    assert snap["active_asks"] == [sibling_id]

    assert ask_nowait(fake, "a1") == "asked a1"
    new_a_id = ask_id_of("a1")
    assert new_a_id != old_a_id
    assert set(snapshot()["active_asks"]) == {sibling_id, new_a_id}

    generation = int(snapshot()["generation"])
    notify.emit(
        {
            "v": 1,
            "session": SESSION,
            "generation": generation,
            "id": f"old-close-{uuid.uuid4().hex}",
            "source": "lead",
            "kind": "close",
            "ask_id": old_a_id,
        }
    )
    assert set(snapshot()["active_asks"]) == {sibling_id, new_a_id}


def test_r4_missing_notifier_wait_result_unchanged(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, "w1")
    assert ask_nowait(fake, "w1") == "asked w1"
    append_turn(session, "did it\nSTATUS: done")
    shutil.rmtree(hd_env.notify_dir(), ignore_errors=True)
    output = wait.cmd_wait(["w1"], client_of(fake), NullZCodeAdapter())
    assert "did it" in output
    assert "STATUS: done" in output
    assert state.exists("w1", "ask-end")
    snap = snapshot()
    assert snap["generation"] == 0
    assert snap["active_asks"] == []


def test_r4_restart_adopts_pending_then_final_done_eligible(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, "w1")
    assert ask_nowait(fake, "w1") == "asked w1"
    pending_id = ask_id_of("w1")
    started = notify.start(SESSION)
    assert started["generation"] == 2
    snap = snapshot()
    assert snap["active_asks"] == [pending_id]
    assert snap["asks"][0]["origin_generation"] == 1
    assert snap["asks"][0]["generation"] == 2

    suppressed = notify.emit(
        {
            "v": 1,
            "session": SESSION,
            "generation": 2,
            "id": f"done-early-{uuid.uuid4().hex}",
            "source": "lead",
            "kind": "done",
        }
    )
    assert suppressed["snapshot"]["delivery_eligible"] is False
    assert suppressed["snapshot"]["delivery_attempts"] == 0

    append_turn(session, "did it\nSTATUS: done")
    output = wait.cmd_wait(["w1"], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in output
    snap = snapshot()
    assert snap["active_asks"] == []
    assert snap["phase"] == "working"

    final = notify.emit(
        {
            "v": 1,
            "session": SESSION,
            "generation": 2,
            "id": f"done-final-{uuid.uuid4().hex}",
            "source": "lead",
            "kind": "done",
        }
    )
    assert final["snapshot"]["delivery_eligible"] is True
    assert final["snapshot"]["delivery_attempts"] == 0


def test_seam_hd_ask_wait_and_status_with_fake_herdr(hd_env: HdEnv) -> None:
    spawned = hd_env.hd("spawn", "sc1", "scout")
    assert spawned.returncode == 0, spawned.output
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        'turn(session, "mapped it\\nSTATUS: done")\n',
    )
    asked = hd_env.hd("ask", "sc1", "Map it.", "--no-wait")
    assert asked.returncode == 0, asked.output
    assert asked.output.strip() == "asked sc1"
    status = hd_env.hd("status", "--json")
    assert status.returncode == 0, status.output
    record = json.loads(status.output)
    assert record["session"] == SESSION
    assert len(record["active_asks"]) == 1
    assert record["delivery_attempts"] == 0
    assert record["attention_id"] is None

    waited = hd_env.hd("wait", "sc1")
    assert waited.returncode == 0, waited.output
    assert "STATUS: done" in waited.output
    status = hd_env.hd("status", "--json")
    record = json.loads(status.output)
    assert record["active_asks"] == []
    assert record["phase"] == "working"
    assert record["delivery_attempts"] == 0


def test_r4_delayed_old_close_after_name_reuse_keeps_replacement(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake, "w1")

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        append_turn(session, "did it\nSTATUS: done")
        return completed()

    fake.prompt_handler = handler
    output = ask.cmd_ask(["w1", "Do it."], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in output
    old_id = ask_id_of("w1")
    old_generation = int(state.read("w1", "notify-generation"))
    assert snapshot()["active_asks"] == []

    repeated = wait.cmd_wait(["w1"], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in repeated
    assert snapshot()["active_asks"] == []

    fake.prompt_handler = None
    assert ask_nowait(fake, "w1") == "asked w1"
    new_id = ask_id_of("w1")
    assert new_id != old_id
    assert snapshot()["active_asks"] == [new_id]

    notify.emit(
        {
            "v": 1,
            "session": SESSION,
            "generation": old_generation,
            "id": f"delayed-close-{uuid.uuid4().hex}",
            "source": "lead",
            "kind": "close",
            "ask_id": old_id,
        }
    )
    assert snapshot()["active_asks"] == [new_id]


def test_review_delayed_settlement_close_keeps_replacement(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake, "w1")
    assert ask_nowait(fake, "w1") == "asked w1"
    old_id = ask_id_of("w1")
    append_turn(session, "did it\nSTATUS: done")
    original_close = ask.publish_notify_close
    paused = threading.Event()
    release = threading.Event()
    pinned: list[ask.NotifyIdentity | None] = []

    def pausing_close(
        name: str,
        *,
        client: HerdrClient | None = None,
        zcode: Any = None,
        notify_identity: ask.NotifyIdentity | None = None,
    ) -> None:
        pinned.append(notify_identity)
        if notify_identity is not None and notify_identity.ask_id == old_id:
            paused.set()
            release.wait(timeout=5)
        original_close(name, client=client, zcode=zcode, notify_identity=notify_identity)

    monkeypatch.setattr(ask, "publish_notify_close", pausing_close)
    results: list[str] = []
    errors: list[BaseException] = []

    def settle() -> None:
        try:
            results.append(wait.cmd_wait(["w1"], client_of(fake), NullZCodeAdapter()))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    thread = threading.Thread(target=settle, name="delayed-settle")
    thread.start()
    try:
        assert paused.wait(timeout=5)
        ask.begin_notify_ask("w1", client=client_of(fake), zcode=NullZCodeAdapter())
        new_id = ask_id_of("w1")
        assert new_id != old_id
        assert set(snapshot()["active_asks"]) == {old_id, new_id}
    finally:
        release.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert errors == []
    assert "STATUS: done" in results[0]
    assert pinned[0] is not None and pinned[0].ask_id == old_id
    assert snapshot()["active_asks"] == [new_id]


def test_review_simultaneous_first_registration_counts_both(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "ca", role="scout")
    setup_agent(paths, fake, "cb", role="scout")
    barrier = threading.Barrier(2)
    seen: set[str] = set()
    seen_lock = threading.Lock()
    original_status = notify.status

    def status_wrapper(
        session: str | None = None,
        *,
        all: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> Any:
        result = original_status(session, all=all, env=env)
        thread_name = threading.current_thread().name
        with seen_lock:
            first = thread_name not in seen
            seen.add(thread_name)
        if first and thread_name in {"begin-ca", "begin-cb"}:
            barrier.wait(timeout=5)
        return result

    monkeypatch.setattr(notify, "status", status_wrapper)
    errors: list[BaseException] = []

    def begin(name: str) -> None:
        try:
            ask.begin_notify_ask(name, client=client_of(fake), zcode=NullZCodeAdapter())
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    threads = [
        threading.Thread(target=begin, args=(name,), name=f"begin-{name}") for name in ("ca", "cb")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert errors == []
    snap = snapshot()
    assert snap["generation"] == 1
    assert set(snap["active_asks"]) == {ask_id_of("ca"), ask_id_of("cb")}
    assert len(snap["asks"]) == 2


def test_review_empty_identity_stop_keeps_replacement(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "w1")
    assert ask_id_of("w1") == ""
    original_close = ask.publish_notify_close
    seen_identity: list[ask.NotifyIdentity | None] = []

    def replacing_close(
        name: str,
        *,
        client: HerdrClient | None = None,
        zcode: Any = None,
        notify_identity: ask.NotifyIdentity | None = None,
    ) -> None:
        seen_identity.append(notify_identity)
        ask.begin_notify_ask(name, client=client_of(fake), zcode=NullZCodeAdapter())
        original_close(name, client=client, zcode=zcode, notify_identity=notify_identity)

    monkeypatch.setattr(ask, "publish_notify_close", replacing_close)
    stopped = spawn.cmd_stop("w1", client=client_of(fake), zcode=NullZCodeAdapter())
    assert stopped.startswith("stopped w1")
    assert seen_identity == [None]
    replacement_id = ask_id_of("w1")
    assert replacement_id
    assert snapshot()["active_asks"] == [replacement_id]


def test_review_redundant_stop_after_done_keeps_done_eligible(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake, "w1")

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        append_turn(session, "did it\nSTATUS: done")
        return completed()

    fake.prompt_handler = handler
    output = ask.cmd_ask(["w1", "Do it."], client_of(fake), NullZCodeAdapter())
    assert "STATUS: done" in output
    generation = int(snapshot()["generation"])
    done = notify.emit(
        {
            "v": 1,
            "session": SESSION,
            "generation": generation,
            "id": f"done-{uuid.uuid4().hex}",
            "source": "lead",
            "kind": "done",
        }
    )
    assert done["snapshot"]["phase"] == "done"
    assert done["snapshot"]["delivery_eligible"] is True
    stopped = spawn.cmd_stop("w1", client=client_of(fake), zcode=NullZCodeAdapter())
    assert stopped.startswith("stopped w1")
    snap = snapshot()
    assert snap["active_asks"] == []
    assert snap["phase"] == "done"
    assert snap["delivery_eligible"] is True
    assert snap["delivery_attempts"] == 0


def test_review_rework_rounds_in_public_asks(
    paths: Paths, fake: FakeHerdr, recorder: EmitRecorder
) -> None:
    session = setup_agent(paths, fake, "w1")
    captured: list[tuple[Any, Any, str]] = []

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 1:
            append_turn(session, "first\nSTATUS: done")
        elif index == 2:
            entry = snapshot()["asks"][0]
            captured.append((entry["rework_round"], entry["rework_limit"], entry["phase"]))
            append_turn(session, "second\nSTATUS: done")
        else:
            entry = snapshot()["asks"][0]
            captured.append((entry["rework_round"], entry["rework_limit"], entry["phase"]))
            (paths.repo / "fixed").touch()
            append_turn(session, "fixed\nSTATUS: done")
        return completed()

    fake.prompt_handler = handler
    output = ask.cmd_ask(
        ["w1", "Do it.\nCheck: `test -f fixed`"], client_of(fake), NullZCodeAdapter()
    )
    assert "--- autofix 1/2" in output
    assert "--- autofix 2/2" in output
    assert "STATUS: done" in output
    assert captured == [(1, 2, "reworking"), (2, 2, "reworking")]
    rounds = [
        (event.get("rework_round"), event.get("rework_limit"))
        for event in recorder.events
        if event.get("kind") == "progress"
        and event.get("phase") == "reworking"
        and event.get("ask_id") == ask_id_of("w1")
    ]
    assert rounds == [(1, 2), (2, 2)]
    assert snapshot()["active_asks"] == []

    generation = int(snapshot()["generation"])

    def raw(event_id: str, kind: str, **extra: Any) -> dict[str, Any]:
        return notify.emit(
            {
                "v": 1,
                "session": SESSION,
                "generation": generation,
                "id": event_id,
                "source": "lead",
                "kind": kind,
                **extra,
            }
        )

    raw(
        "raw-rework-1",
        "progress",
        phase="reworking",
        ask_id="raw-rework",
        rework_round=1,
        rework_limit=2,
    )
    entry = snapshot()["asks"][0]
    assert (entry["rework_round"], entry["rework_limit"]) == (1, 2)
    raw("raw-rework-2", "progress", phase="working", ask_id="raw-rework")
    entry = snapshot()["asks"][0]
    assert (entry["rework_round"], entry["rework_limit"], entry["phase"]) == (None, None, "working")
    raw("raw-rework-3", "close", ask_id="raw-rework")
    assert snapshot()["active_asks"] == []


def test_final_initial_dispatch_failure_keeps_replacement(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    original: list[str] = []

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        original.append(ask_id_of(name))
        ask.begin_notify_ask(name, client=client_of(fake), zcode=NullZCodeAdapter())
        return completed(returncode=1, stderr="initial boom")

    fake.prompt_handler = handler
    with pytest.raises(HdError, match="initial boom"):
        ask.cmd_ask(["w1", "Do it."], client_of(fake), NullZCodeAdapter())
    replacement = ask_id_of("w1")
    assert original and replacement != original[0]
    assert snapshot()["active_asks"] == [replacement]
    assert not state.exists("w1", "ask-end")


def test_final_retry_dispatch_failure_keeps_replacement(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, "w1")
    original: list[str] = []

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 1:
            append_error(session, "provider overloaded")
            return completed()
        original.append(ask_id_of(name))
        ask.begin_notify_ask(name, client=client_of(fake), zcode=NullZCodeAdapter())
        return completed(returncode=1, stderr="retry boom")

    fake.prompt_handler = handler
    with pytest.raises(HdError, match="retry boom"):
        ask.cmd_ask(["w1", "Do it."], client_of(fake), NullZCodeAdapter())
    replacement = ask_id_of("w1")
    assert original and replacement != original[0]
    assert snapshot()["active_asks"] == [replacement]
    assert not state.exists("w1", "ask-end")


def test_final_zcode_dispatch_exception_keeps_replacement(paths: Paths, fake: FakeHerdr) -> None:
    zcode_session = setup_agent(paths, fake, "z1", kind="zcode")
    zdir = paths.run_dir / "z1.zcode"
    zdir.mkdir(parents=True, exist_ok=True)
    (zdir / "pane").write_text("p1\n", encoding="utf-8")
    fake.agents["p1"] = Agent(pane="p1", session=zcode_session)
    original: list[str] = []

    class ReplacingZCode:
        def in_flight(self, name: str) -> bool:
            return False

        def pane(self, name: str) -> str:
            return "p1"

        def dispatch_prompt(
            self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
        ) -> str:
            original.append(ask_id_of(name))
            ask.begin_notify_ask(name, client=client_of(fake), zcode=cast(ZCodeAdapter, self))
            raise HdError("zcode dispatch denied")

    with pytest.raises(HdError, match="zcode dispatch denied"):
        ask.cmd_ask(["z1", "Do it."], client_of(fake), cast(ZCodeAdapter, ReplacingZCode()))
    replacement = ask_id_of("z1")
    assert original and replacement != original[0]
    assert snapshot()["active_asks"] == [replacement]
    assert not state.exists("z1", "ask-end")


def test_final_fallback_refreshes_pane_and_restart_retains_ask(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake, "w1")
    state.write_raw("w1", "fallback", '[{"harness":"pi","model":"prov/m2","thinking":""}]\n')

    def fake_spawn(name: str, slot: str, **kwargs: Any) -> str:
        assert kwargs.get("keep_ask_state") is True
        fake.agents[hd_env.target(name)].pane = "p2"
        state.write(name, "pane", "p2")
        return "spawned"

    monkeypatch.setattr(spawn, "cmd_spawn", fake_spawn)

    def handler(name: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 3:
            return completed(returncode=1, stderr="timeout")
        (paths.run_dir / "w1-01.md").write_text("partial\n", encoding="utf-8")
        append_error(session, "overloaded")
        return completed()

    fake.prompt_handler = handler
    output = ask.cmd_ask(["w1", "Do it."], client_of(fake), NullZCodeAdapter())
    assert "--- fallback:" in output
    assert "STATUS: still_working" in output
    original_id = ask_id_of("w1")
    snap = snapshot()
    assert snap["active_asks"] == [original_id]
    assert snap["asks"][0]["origin_generation"] == 1

    class ProbeClient:
        def __init__(self) -> None:
            self.probed: list[str] = []

        def pane_get(
            self, pane: str, *, timeout: float | None = None
        ) -> subprocess.CompletedProcess[str]:
            self.probed.append(pane)
            if pane == "p2":
                return completed()
            return completed(
                returncode=1,
                stderr=json.dumps({"error": {"code": "pane_not_found"}}),
            )

    probe = ProbeClient()
    started = notify.start(SESSION, client=cast(HerdrClient, probe))
    assert started["accepted"] is True
    assert probe.probed == ["p2"]
    snap = snapshot()
    assert snap["active_asks"] == [original_id]
    assert snap["asks"][0]["origin_generation"] == 1
    assert snap["asks"][0]["generation"] == 2


def test_final_delegate_working_clears_rework_counters(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    assert ask_nowait(fake, "w1") == "asked w1"
    ask_id = ask_id_of("w1")
    generation = int(snapshot()["generation"])
    ask.publish_notify_progress(
        "w1",
        "reworking",
        client=client_of(fake),
        zcode=NullZCodeAdapter(),
        rework_round=1,
        rework_limit=2,
    )
    entry = snapshot()["asks"][0]
    assert (entry["rework_round"], entry["rework_limit"], entry["phase"]) == (
        1,
        2,
        "reworking",
    )
    delegate_env = {
        "HOME": str(paths.home),
        "XDG_CACHE_HOME": str(paths.cache),
        "HERDR_ENV": "1",
        "HERDR_PANE_ID": "p1",
        "HD_WORKER": "1",
        "HD_NOTIFY": "off",
    }
    result = notify.emit(
        {
            "v": 1,
            "session": SESSION,
            "generation": generation,
            "id": f"delegate-working-{uuid.uuid4().hex}",
            "source": "delegate",
            "kind": "progress",
            "phase": "working",
            "ask_id": ask_id,
        },
        env=delegate_env,
    )
    assert result["accepted"] is True
    entry = snapshot()["asks"][0]
    assert (entry["rework_round"], entry["rework_limit"], entry["phase"]) == (
        None,
        None,
        "working",
    )
