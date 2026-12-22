from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

import hdlib.ask as ask
import hdlib.brief as briefs
import hdlib.cli as cli
import hdlib.gates as gates
import hdlib.gitops as gitops
import hdlib.journal as journal
import hdlib.locks as locks
import hdlib.pi_rpc as pi_rpc
import hdlib.reply as reply_module
import hdlib.spawn as spawn
import hdlib.state as state
import hdlib.verify as verify
import hdlib.wait as wait
import pytest
from conftest import FakeTransport as BaseFakeTransport
from conftest import pid_alive
from hdlib.errors import HdError
from hdlib.transport import TurnResult, WorkerTransport

VALID_BRIEF = """\
Goal: add two observable behaviors.
Context:
- `src/a.txt` holds the input the executor reads first.
Decisions:
- D1: keep the change inside the two source files.
Requirements:
- R1: the first behavior is observable.
- R2: the second behavior is observable.
Removes: nothing
Traps:
- none — fixture
Acceptance:
- Seam: the command under test.
- R1: input-a → expected-a
- R2: input-b → expected-b
Scope: `src/a.txt` `src/b.txt`
Check: `test -f src/a.txt`
"""


def completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout


def init_repo(path: Path) -> Path:
    repo = path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    (repo / "src").mkdir()
    (repo / "src" / "a.txt").write_text("a\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "init")
    return repo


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
    repo = init_repo(root)
    config = root / "config.json"
    config.write_text(
        json.dumps({"default": {"harness": "pi", "model": "prov/m1"}}), encoding="utf-8"
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "config-home"))
    monkeypatch.setenv("HD_CONFIG", str(config))
    monkeypatch.delenv("HD_SESSION", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.setenv("HERDR_PANE_ID", "test:p0")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w1")
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    for var in ("HD_HARNESS", "HD_MODEL", "HD_THINKING", "HD_PI_EXTENSIONS"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.chdir(repo)
    return Paths(
        tmp=root,
        home=home,
        cache=cache,
        repo=repo,
        config=config,
        sessions=sessions,
        run_dir=cache / "herdr-delegate" / "sessions" / "h1_test_p0",
        run_root=cache / "herdr-delegate",
    )


@pytest.fixture(autouse=True)
def fast_reply_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask, "REPLY_SETTLE_DELAYS_S", (0.0, 0.0))


class FakeHerdr(BaseFakeTransport):
    """FakeTransport adapter preserving the legacy prompt_handler test seam."""

    def __init__(self, checkout: Path, session_dir: Path) -> None:
        super().__init__(session_dir)
        self.checkout = checkout
        self.session_dir = session_dir
        self.prompt_handler: Any = None
        self.wait_rc = 0
        self.screens: dict[str, str] = {}
        self.pane_close_rc = 0

    def add_agent(self, name: str, *, status: str = "idle", kind: str = "pi") -> Path:
        assert self.session_dir is not None
        session = self.session_dir / f"{name}.jsonl"
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text("", encoding="utf-8")
        mapped = {"blocked": "blocked_ui", "done": "idle"}.get(status, status)
        self.add_worker(name, state=mapped, session_file=str(session))  # type: ignore[arg-type]
        return session

    def prompt(self, run_dir: Path, name: str, text: str) -> int:
        self.calls.append(["prompt", name, text])
        worker = self.workers.get(name)
        if worker is None or self.probe(run_dir, name) == "dead":
            raise HdError(f"no worker {name}")
        turn_id = self.turn_counters.get(name, 0) + 1
        self.turn_counters[name] = turn_id
        self.prompts.append((name, text))
        worker.state = "working"
        handler_result: Any = None
        if self.prompt_handler is not None:
            handler_result = self.prompt_handler(name, text, len(self.prompts))
        if isinstance(handler_result, subprocess.CompletedProcess):
            if handler_result.returncode != 0:
                message = (handler_result.stdout + handler_result.stderr).strip()
                raise HdError(message or f"prompt failed for {name}")
            session_path = worker.session_file
            reply_text = ""
            provider = ""
            if session_path and Path(session_path).is_file():
                entries = (
                    Path(session_path).read_text(encoding="utf-8", errors="replace").splitlines()
                )
                try:
                    reply_text = reply_module.reply_text(entries)
                    provider = reply_module.provider_error(entries)
                except Exception:
                    reply_text = ""
                    provider = ""
            status_value = "provider_error" if provider else "done"
            result = TurnResult(
                turn_id=turn_id,
                generation=worker.generation,
                status=status_value,  # type: ignore[arg-type]
                text=reply_text or "done\nSTATUS: done",
                error=provider or None,
                ctx="",
                blocked_ui=None,
                session_file=session_path,
            )
        elif isinstance(handler_result, TurnResult):
            result = TurnResult(
                turn_id=turn_id,
                generation=worker.generation,
                status=handler_result.status,
                text=handler_result.text,
                error=handler_result.error,
                ctx=handler_result.ctx,
                blocked_ui=handler_result.blocked_ui,
                session_file=handler_result.session_file or worker.session_file,
                compaction_starts=handler_result.compaction_starts,
                compaction_ends=handler_result.compaction_ends,
                compaction_errors=handler_result.compaction_errors,
                auto_retries=handler_result.auto_retries,
            )
        else:
            queued = self.results.get(name, [])
            template = queued.pop(0) if queued else None
            result = TurnResult(
                turn_id=turn_id,
                generation=worker.generation,
                status=template.status if template else "done",
                text=template.text if template else "done\nSTATUS: done",
                error=template.error if template else None,
                ctx=template.ctx if template else "",
                blocked_ui=template.blocked_ui if template else None,
                session_file=worker.session_file,
                compaction_starts=template.compaction_starts if template else 0,
                compaction_ends=template.compaction_ends if template else 0,
                compaction_errors=template.compaction_errors if template else 0,
                auto_retries=template.auto_retries if template else 0,
            )
        self.pending[(name, turn_id)] = result
        self.last_texts[name] = result.text
        if result.status == "blocked_ui":
            worker.state = "blocked_ui"
            worker.blocked_ui = result.blocked_ui
        return turn_id


@pytest.fixture
def fake(paths: Paths) -> FakeHerdr:
    return FakeHerdr(paths.repo, paths.sessions)


def client_of(fake: FakeHerdr) -> WorkerTransport:
    return cast(WorkerTransport, fake)


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return time.monotonic()

    def sleep(self, seconds: float) -> None:
        _ = seconds


def pi_reply(text: str, tokens: int = 1000) -> dict[str, Any]:
    return {
        "type": "message",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": {"input": tokens, "cacheRead": 0, "cacheWrite": 0},
        },
    }


def timestamped_reply(text: str, timestamp: int | str) -> dict[str, Any]:
    record = pi_reply(text)
    record["timestamp"] = timestamp
    return record


def iso_ts(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace("+00:00", "Z")


def pi_error(message: str) -> dict[str, Any]:
    return {
        "type": "message",
        "message": {
            "role": "assistant",
            "stopReason": "error",
            "errorMessage": message,
        },
    }


def write_session(path: Path, *records: dict[str, Any]) -> None:
    path.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")


def append_session(path: Path, *records: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record) + "\n")


def setup_agent(
    paths: Paths,
    fake: FakeHerdr,
    name: str = "w1",
    *,
    role: str = "worker",
    status: str = "idle",
    model: str = "prov/m1",
) -> Path:
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    state.write_role(name, role)
    state.write_slot(name, role)
    state.write_kind(name, "pi")
    state.write_model(name, model)
    state.write_cwd(name, str(paths.repo))
    state.write_raw(name, "fallback", "[]\n")
    return fake.add_agent(name, status=status)


def make_ask_call(paths: Paths, fake: FakeHerdr, *arguments: str) -> str:
    return ask.cmd_ask(arguments, client_of(fake))


def finish_agent(paths: Paths, fake: FakeHerdr, name: str = "w1") -> str:
    return ask.finish(name, 600000, transport=client_of(fake))


def journal_events(paths: Paths) -> list[dict[str, Any]]:
    target = paths.run_root / "journal.jsonl"
    return [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]


def test_cmd_ask_no_wait_writes_state_and_leaves_the_ask_open(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    brief = "Do the work.\n\nScope: `src/a.txt`\nCheck: `true`"
    output = make_ask_call(paths, fake, "w1", brief, "--no-wait")
    assert output == "asked w1"
    assert state.exists("w1", "ask-start")
    assert not state.exists("w1", "ask-end")
    out = Path(state.read_out("w1"))
    assert out.name == "w1-01.md"
    assert Path(str(out)[:-3] + ".brief").read_text(encoding="utf-8") == brief + "\n"
    assert state.read_scope("w1") == ["src/a.txt"]
    assert state.read_base("w1")
    assert state.read_check("w1") == "true"
    assert len(fake.prompts) == 1
    prompt_name, message = fake.prompts[0]
    assert prompt_name == "w1"
    assert state.read_turn_id("w1") is not None
    assert f"OUTPUT_FILE: {out}" in message


def test_cmd_ask_clears_timing_and_provider_error_state(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    state.write_reply_ts("w1", 123)
    state.write_submit_ts("w1", 123)
    state.write_turn_start("w1", 123)
    state.write_model_s("w1", 123)
    state.write_gates_s("w1", 123)
    state.write_provider_errors("w1", ["stale"])
    state.append_archived_provider_errors("w1", ["stale"])
    state.write_ask_end("w1", 123)
    state.write_tried_errors("w1", ["stale"])
    output = make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert output == "asked w1"
    assert state.read_ask_start("w1") is not None
    assert state.read_submit_ts("w1") is not None
    assert state.read_turn_start("w1") is not None
    assert state.read_model_s("w1") == 0
    assert state.read_gates_s("w1") == 0
    assert not state.exists("w1", "reply-ts")
    assert not state.exists("w1", "provider-errors")
    assert not state.exists("w1", "archived-provider-errors")
    assert not state.exists("w1", "ask-end")
    assert state.read_tried_errors("w1") == []


def test_cmd_ask_synchronous_passes_wait_without_until(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake)

    def reply(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("ok\nSTATUS: done"))
        return completed()

    fake.prompt_handler = reply
    output = make_ask_call(paths, fake, "w1", "Q", "--timeout", "12345")
    assert "STATUS: done" in output
    assert len(fake.prompts) == 1
    assert fake.prompts[0][0] == "w1"


def test_cmd_ask_synchronous_done_has_no_unsettled_hint(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake)

    def reply(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = reply
    output = make_ask_call(paths, fake, "w1", "Q")
    assert "STATUS: done" in output
    assert "[unsettled" not in output
    assert state.exists("w1", "ask-end")


def test_cmd_ask_validates_a_file_brief_then_accepts_a_bare_followup(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)

    def reply(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("did it\nSTATUS: done"))
        return completed()

    fake.prompt_handler = reply
    brief_file = paths.tmp / "brief.md"
    brief_file.write_text(VALID_BRIEF, encoding="utf-8")
    output = make_ask_call(paths, fake, "w1", f"@{brief_file}")
    assert "did it" in output
    assert state.brief_validated("w1")
    assert state.exists("w1", "ask-end")
    followup = paths.tmp / "followup.md"
    followup.write_text("Decision: (a).\n", encoding="utf-8")
    assert make_ask_call(paths, fake, "w1", f"@{followup}", "--no-wait") == "asked w1"
    assert len(fake.prompts) == 2


def test_cmd_ask_rejects_a_one_line_brief_before_any_dispatch(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    brief_file = paths.tmp / "bad.md"
    brief_file.write_text(
        "Goal: x. Context: y. Decisions: z. Requirements: R1. Acceptance: a -> b."
        " Scope: `src/`. Check: `true`\n",
        encoding="utf-8",
    )
    with pytest.raises(HdError, match="missing section"):
        make_ask_call(paths, fake, "w1", f"@{brief_file}", "--no-wait")
    assert fake.prompts == []
    assert not state.exists("w1", "ask-start")


def test_cmd_ask_worker_red_skip_with_reason(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    make_ask_call(paths, fake, "w1", VALID_BRIEF + "Red: skip (docs only)\n", "--no-wait")
    assert state.red_skip("w1")
    assert state.read_red_cmd("w1") == ""
    assert len(fake.prompts) == 1
    state.write_ask_end("w1", 9999999999)
    setup_agent(paths, fake, "w2")
    make_ask_call(paths, fake, "w2", VALID_BRIEF + "Red: skip-check.sh\n", "--no-wait")
    assert not state.red_skip("w2")
    assert state.read_red_cmd("w2") == "skip-check.sh"


def test_followup_red_prose_ignored(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    state.touch_brief_validated("w1")
    make_ask_call(paths, fake, "w1", "Fix bug.\nRed: explain why it failed\n", "--no-wait")
    assert state.read_red_cmd("w1") == ""
    assert state.red_skip("w1") is False
    assert len(fake.prompts) == 1


def test_followup_red_backtick_and_skip(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    state.touch_brief_validated("w1")
    make_ask_call(paths, fake, "w1", "Fix bug.\nRed: `pytest -q tests/x.py`\n", "--no-wait")
    assert state.read_red_cmd("w1") == "pytest -q tests/x.py"
    assert state.red_skip("w1") is False
    fake.set_state("w1", "idle")
    state.close_ask("w1")
    make_ask_call(paths, fake, "w1", "Fix bug.\nRed: skip (refactor)\n", "--no-wait")
    assert state.red_skip("w1") is True
    assert state.read_red_cmd("w1") == ""


def test_followup_red_stub_rejected(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    state.touch_brief_validated("w1")
    with pytest.raises(HdError):
        make_ask_call(paths, fake, "w1", "Fix bug.\nRed: `true`\n", "--no-wait")
    assert fake.prompts == []
    with pytest.raises(HdError):
        make_ask_call(paths, fake, "w1", "Fix bug.\nRed: ``\n", "--no-wait")
    assert fake.prompts == []


def test_settle_cancelled_journals_ask(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    submitted = int(time.time()) - 5
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_turn_start("w1", submitted)
    turn = TurnResult(
        turn_id=1,
        generation=1,
        status="cancelled",
        text="",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
    )
    result = ask.settle_ask(
        "w1", 5000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
    )
    assert result.settled
    assert result.output.startswith("STATUS: cancelled")
    asks = [event for event in journal_events(paths) if event.get("event") == "ask"]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: cancelled"
    assert isinstance(asks[0]["model_s"], int) and asks[0]["model_s"] >= 0


def test_settle_worker_exited_journals_ask(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    submitted = int(time.time()) - 5
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_turn_start("w1", submitted)
    turn = TurnResult(
        turn_id=1,
        generation=1,
        status="worker_exited",
        text="",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
    )
    result = ask.settle_ask(
        "w1", 5000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
    )
    assert result.settled
    assert result.output.startswith("STATUS: worker_exited")
    asks = [event for event in journal_events(paths) if event.get("event") == "ask"]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: worker_exited"
    assert isinstance(asks[0]["model_s"], int) and asks[0]["model_s"] >= 0


def test_stop_respects_settle_lock(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("done\nSTATUS: done"))
    submitted = int(time.time()) - 5
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_turn_start("w1", submitted)
    state.write_base("w1", gitops.snapshot_tree(str(paths.repo)))
    state.write_scope("w1", ["tracked.txt"])
    state.write_head("w1", git(paths.repo, "rev-parse", "HEAD"))
    turn = TurnResult(
        turn_id=1,
        generation=1,
        status="done",
        text="done\nSTATUS: done",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
    )
    entered = threading.Event()
    release = threading.Event()
    original = gates.run_concurrent

    def paused(*args: Any, **kwargs: Any) -> list[str]:
        entered.set()
        release.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(gates, "run_concurrent", paused)
    errors: list[BaseException] = []

    def run_finish() -> None:
        try:
            ask.finish("w1", 600000, transport=client_of(fake), turn=turn)
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    def run_stop() -> None:
        try:
            spawn.cmd_stop("w1", transport=client_of(fake))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    finish_thread = threading.Thread(target=run_finish)
    finish_thread.start()
    assert entered.wait(10)
    stop_thread = threading.Thread(target=run_stop)
    stop_thread.start()
    time.sleep(0.3)
    release.set()
    finish_thread.join(timeout=10)
    stop_thread.join(timeout=10)
    assert not finish_thread.is_alive()
    assert not stop_thread.is_alive()
    assert errors == []
    asks = [event for event in journal_events(paths) if event.get("event") == "ask"]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: done"


def test_stop_during_failing_check_journals_worker_exited_once(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("done\nSTATUS: done"))
    submitted = int(time.time()) - 5
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_turn_start("w1", submitted)
    state.write_base("w1", gitops.snapshot_tree(str(paths.repo)))
    state.write_scope("w1", ["tracked.txt"])
    state.write_head("w1", git(paths.repo, "rev-parse", "HEAD"))
    state.write_check("w1", "exit 1")
    turn = TurnResult(
        turn_id=1,
        generation=1,
        status="done",
        text="done\nSTATUS: done",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
    )
    entered = threading.Event()
    release = threading.Event()
    original = verify.run_check

    def paused_check(*args: Any, **kwargs: Any) -> tuple[int, str]:
        entered.set()
        release.wait(timeout=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(verify, "run_check", paused_check)
    finish_errors: list[BaseException] = []
    stop_errors: list[BaseException] = []

    def run_finish() -> None:
        try:
            ask.finish("w1", 600000, transport=client_of(fake), turn=turn)
        except BaseException as error:  # noqa: BLE001 - surfaced below
            finish_errors.append(error)

    def run_stop() -> None:
        try:
            spawn.cmd_stop("w1", transport=client_of(fake))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            stop_errors.append(error)

    finish_thread = threading.Thread(target=run_finish)
    finish_thread.start()
    assert entered.wait(10)
    stop_thread = threading.Thread(target=run_stop)
    stop_thread.start()
    stop_deadline = time.monotonic() + 10
    while "w1" not in fake.stops and time.monotonic() < stop_deadline:
        time.sleep(0.05)
    assert "w1" in fake.stops
    release.set()
    finish_thread.join(timeout=10)
    stop_thread.join(timeout=10)
    assert not finish_thread.is_alive()
    assert not stop_thread.is_alive()
    assert len(finish_errors) == 1
    assert isinstance(finish_errors[0], HdError)
    assert stop_errors == []
    assert state.exists("w1", "ask-end")
    asks = [
        event
        for event in journal_events(paths)
        if event.get("event") == "ask" and event.get("name") == "w1"
    ]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: worker_exited"
    assert isinstance(asks[0]["model_s"], int) and asks[0]["model_s"] >= 0
    assert isinstance(asks[0]["reply_ts"], int)


def test_dispatch_pending_prompt_journals_on_error_on_dead_worker(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake, "w1")
    submitted = int(time.time()) - 10
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_turn_start("w1", submitted)
    state.write_reply_ts("w1", submitted + 5)
    state.write_model_s("w1", 5)
    state.write_turn_id("w1", 1)
    pending_data: dict[str, Any] = {
        "rounds": 1,
        "reasons": ["check"],
        "output": "--- autofix 1/2: check",
        "old_turn_id": 1,
    }
    state.write_pending("w1", "autofix", "fix it", pending_data)
    fake.set_probe("w1", "dead")
    with pytest.raises(HdError):
        ask.dispatch_pending_prompt("w1", transport=client_of(fake), deadline=time.monotonic() + 5)
    assert state.read_pending("w1") is None
    assert not state.exists("w1", "pending-prefix")
    assert state.exists("w1", "ask-end")
    asks = [
        event
        for event in journal_events(paths)
        if event.get("event") == "ask" and event.get("name") == "w1"
    ]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: worker_exited"
    assert asks[0]["final_outcome"] == "worker_exited"
    assert asks[0]["reply_ts"] == submitted + 5
    assert asks[0]["model_s"] == 5
    state.write_pending("w1", "autofix", "fix it", pending_data)
    with pytest.raises(HdError):
        ask.dispatch_pending_prompt("w1", transport=client_of(fake), deadline=time.monotonic() + 5)
    assert state.read_pending("w1") is None
    asks_after = [
        event
        for event in journal_events(paths)
        if event.get("event") == "ask" and event.get("name") == "w1"
    ]
    assert len(asks_after) == 1
    setup_agent(paths, fake, "w2")
    state.write_ask_start("w2", submitted)
    state.write_submit_ts("w2", submitted)
    state.write_pending("w2", "autofix", "fix it", {"rounds": 1, "reasons": ["check"]})
    fake.set_probe("w2", "dead")
    with pytest.raises(HdError):
        ask.dispatch_pending_prompt("w2", transport=client_of(fake), deadline=time.monotonic() + 5)
    assert state.exists("w2", "ask-end")
    asks_w2 = [
        event
        for event in journal_events(paths)
        if event.get("event") == "ask" and event.get("name") == "w2"
    ]
    assert len(asks_w2) == 1
    assert asks_w2[0]["status"] == "STATUS: worker_exited"
    assert isinstance(asks_w2[0]["reply_ts"], int)
    assert isinstance(asks_w2[0]["model_s"], int) and asks_w2[0]["model_s"] >= 0


def test_wait_dispatch_pending_respects_settle_lock(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    submitted = int(time.time()) - 5
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_pending("w1", "autofix", "fix it", {"rounds": 1, "reasons": ["check"]})
    entered = threading.Event()
    release = threading.Event()
    holder_errors: list[BaseException] = []
    results: list[bool] = []
    dispatch_errors: list[BaseException] = []

    def hold_and_close() -> None:
        try:
            with locks.settle_lock(paths.run_dir, "w1"):
                entered.set()
                release.wait(timeout=10)
                state.close_ask("w1")
        except BaseException as error:  # noqa: BLE001 - surfaced below
            holder_errors.append(error)

    def run_dispatch() -> None:
        try:
            results.append(wait._dispatch_pending("w1", client_of(fake), time.monotonic() + 30))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            dispatch_errors.append(error)

    holder_thread = threading.Thread(target=hold_and_close)
    holder_thread.start()
    assert entered.wait(10)
    dispatch_thread = threading.Thread(target=run_dispatch)
    dispatch_thread.start()
    time.sleep(0.3)
    assert dispatch_thread.is_alive()
    assert results == []
    release.set()
    holder_thread.join(timeout=10)
    dispatch_thread.join(timeout=10)
    assert not holder_thread.is_alive()
    assert not dispatch_thread.is_alive()
    assert holder_errors == []
    assert dispatch_errors == []
    assert results == [False]
    assert fake.prompts == []
    assert state.exists("w1", "ask-end")
    assert state.read_pending("w1") is not None
    target = paths.run_root / "journal.jsonl"
    asks: list[dict[str, Any]] = (
        [event for event in journal_events(paths) if event.get("event") == "ask"]
        if target.exists()
        else []
    )
    assert asks == []


def test_followup_stop_clears_stale_gate_artifacts(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    state.touch_brief_validated("w1")
    make_ask_call(paths, fake, "w1", "First ask.", "--no-wait")
    state.write_lines("w1", "changed", ["src/a.txt"])
    state.write_lines("w1", "outside", ["src/b.txt"])
    state.write_concurrent("w1", ["other"])
    state.write("w1", "red-exit", "1")
    fake.set_state("w1", "idle")
    state.close_ask("w1")
    make_ask_call(paths, fake, "w1", "Second ask.", "--no-wait")
    spawn.cmd_stop("w1", transport=client_of(fake))
    asks = [
        event
        for event in journal_events(paths)
        if event.get("event") == "ask" and event.get("name") == "w1"
    ]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: stopped"
    assert asks[0]["changed"] == []
    assert asks[0]["outside_scope"] == []
    assert asks[0]["concurrent"] == []
    assert asks[0]["red_exit"] is None


def test_settle_terminal_uses_turn_ended_ts(paths: Paths, fake: FakeHerdr) -> None:
    original = TurnResult(
        turn_id=7,
        generation=1,
        status="cancelled",
        text="",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
        ended_ts=105,
    )
    assert pi_rpc._turn_from_dict(pi_rpc._turn_to_dict(original)).ended_ts == 105
    legacy = pi_rpc._turn_to_dict(original)
    del legacy["ended_ts"]
    assert pi_rpc._turn_from_dict(legacy).ended_ts is None
    cases: tuple[tuple[str, Literal["cancelled", "worker_exited"]], ...] = (
        ("w1", "cancelled"),
        ("w2", "worker_exited"),
    )
    for name, status in cases:
        setup_agent(paths, fake, name)
        state.write_ask_start(name, 100)
        state.write_submit_ts(name, 100)
        state.write_turn_start(name, 100)
        turn = TurnResult(
            turn_id=1,
            generation=1,
            status=status,
            text="",
            error=None,
            ctx="",
            blocked_ui=None,
            session_file=None,
            ended_ts=105,
        )
        result = ask.settle_ask(
            name, 5000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
        )
        assert result.settled
        asks = [
            event
            for event in journal_events(paths)
            if event.get("event") == "ask" and event.get("name") == name
        ]
        assert len(asks) == 1
        assert asks[0]["model_s"] == 5
        assert asks[0]["reply_ts"] == 105


def test_settle_terminal_skips_closed_or_missing_ask(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "w1")
    target = paths.run_root / "journal.jsonl"

    def ask_rows() -> list[dict[str, Any]]:
        if not target.exists():
            return []
        return [event for event in journal_events(paths) if event.get("event") == "ask"]

    statuses: tuple[Literal["cancelled", "worker_exited"], ...] = ("cancelled", "worker_exited")
    for status in statuses:
        turn = TurnResult(
            turn_id=1,
            generation=1,
            status=status,
            text="",
            error=None,
            ctx="",
            blocked_ui=None,
            session_file=None,
            ended_ts=105,
        )
        result = ask.settle_ask(
            "w1", 5000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
        )
        assert result.settled
    assert ask_rows() == []
    state.write_ask_start("w1", 100)
    state.write_ask_end("w1", 101)
    for status in statuses:
        turn = TurnResult(
            turn_id=1,
            generation=1,
            status=status,
            text="",
            error=None,
            ctx="",
            blocked_ui=None,
            session_file=None,
            ended_ts=105,
        )
        result = ask.settle_ask(
            "w1", 5000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
        )
        assert result.settled
    assert ask_rows() == []


def test_cmd_ask_sidekick_ignores_check_and_red(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "sk", role="sidekick")
    make_ask_call(
        paths,
        fake,
        "sk",
        "Do check.\nCheck: verify login returns 200\nRed: verify login returns 200\n",
        "--no-wait",
    )
    assert state.read_check("sk") == ""
    assert state.read_red_cmd("sk") == ""
    assert not state.red_skip("sk")
    assert len(fake.prompts) == 1


def test_cmd_ask_logs_a_rejected_readonly_check(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "sc", role="scout")
    with pytest.raises(HdError, match="Check: is not allowed for read-only role scout") as raised:
        make_ask_call(paths, fake, "sc", "Check: `true`", "--no-wait")
    assert fake.prompts == []
    assert str(raised.value) == (
        "Check: is not allowed for read-only role scout; remove Check: from the brief"
    )
    assert not state.exists("sc", "ask-start")
    [event] = journal_events(paths)
    assert event["event"] == "rejected"
    assert event["kind"] == "readonly_check"
    assert event["name"] == "sc"
    assert event["role"] == "scout"
    assert event["project"] == str(paths.repo)
    assert event["reasons"] == [str(raised.value)]


def test_cmd_ask_preserves_policy_refusal_when_journal_is_unwritable(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_agent(paths, fake, "sc", role="scout")
    (paths.run_root / "journal.jsonl").mkdir(parents=True)
    with pytest.raises(HdError) as raised:
        make_ask_call(paths, fake, "sc", "Check: `true`", "--no-wait")
    assert str(raised.value) == (
        "Check: is not allowed for read-only role scout; remove Check: from the brief"
    )
    assert "hd: warning: failed to record rejection in journal:" in capsys.readouterr().err


def test_cmd_ask_logs_a_rejected_worker_brief(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    brief_file = paths.tmp / "bad.md"
    brief_file.write_text(
        "Goal: x. Context: y. Decisions: z. Requirements: R1. Acceptance: a -> b."
        " Scope: `src/`. Check: `true`\n",
        encoding="utf-8",
    )
    with pytest.raises(HdError, match="missing section"):
        make_ask_call(paths, fake, "w1", f"@{brief_file}", "--no-wait")
    assert fake.prompts == []
    [event] = journal_events(paths)
    assert event["event"] == "rejected"
    assert event["kind"] == "worker_brief"
    assert event["name"] == "w1"
    assert event["role"] == "worker"
    assert event["project"] == str(paths.repo)
    assert "missing section(s) on their own line:" in event["reasons"][0]
    assert all(reason != briefs.FIX_BRIEF_HINT for reason in event["reasons"])
    assert all(reason != "Fix the brief per the brief skill." for reason in event["reasons"])
    assert all(reason == reason.strip() and reason for reason in event["reasons"])


def test_cmd_ask_logs_a_rejected_tree_exclusivity(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    setup_agent(paths, fake, "w2")
    state.write_ask_start("w2", int(time.time()))
    with pytest.raises(HdError, match="active ask in") as raised:
        make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert fake.prompts == []
    [event] = journal_events(paths)
    assert event["event"] == "rejected"
    assert event["kind"] == "tree_exclusivity"
    assert event["name"] == "w1"
    assert event["role"] == "worker"
    assert event["project"] == str(paths.repo)
    assert event["reasons"] == [str(raised.value)]
    assert "w2 (worker)" in event["reasons"][0]


def test_cmd_ask_logs_a_rejected_review_gate(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "rv", role="reviewer")
    root = str(gitops.tree_root(paths.repo))
    head = git(paths.repo, "rev-parse", "HEAD").strip()
    branch = git(paths.repo, "rev-parse", "--abbrev-ref", "HEAD").strip() or "HEAD"
    gates.record_review_ask(
        "r0",
        root,
        branch,
        head,
        "prov/m1",
        run_dir=paths.run_dir,
        run_root=paths.run_root,
    )
    gates.record_review_done("r1", "prov/m1", run_root=paths.run_root)
    refusal = gates.check_review_gate(
        "rv",
        root,
        branch,
        head,
        "prov/m1",
        run_root=paths.run_root,
        alive=lambda _rd, _name: True,
    )
    assert refusal is not None and "already reviewed" in refusal, (
        root,
        branch,
        head,
        (paths.run_root / "reviews.jsonl").read_text(encoding="utf-8"),
    )
    with pytest.raises(HdError, match="already reviewed") as raised:
        make_ask_call(paths, fake, "rv", "Review HEAD.", "--no-wait")
    assert fake.prompts == []
    [event] = journal_events(paths)
    assert event["event"] == "rejected"
    assert event["kind"] == "review_gate"
    assert event["name"] == "rv"
    assert event["role"] == "reviewer"
    assert event["project"] == str(paths.repo)
    assert event["reasons"] == [str(raised.value)]
    assert "model prov/m1 already reviewed" in event["reasons"][0]


def test_cmd_ask_operational_aborts_do_not_log_rejected_events(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "rv", role="reviewer", status="working")
    with pytest.raises(HdError, match="not ready for input"):
        make_ask_call(paths, fake, "rv", "Review HEAD.", "--no-wait")
    assert not (paths.run_root / "journal.jsonl").exists()

    fake.set_state("rv", "idle")

    def busy(*_arguments: Any, **_kwargs: Any) -> gates.ReviewAsk:
        raise HdError("review lock busy")

    monkeypatch.setattr(gates, "record_review_ask", busy)
    with pytest.raises(HdError, match="review lock busy"):
        make_ask_call(paths, fake, "rv", "Review HEAD.", "--no-wait")
    assert not (paths.run_root / "journal.jsonl").exists()
    assert fake.prompts == []


def _red_fixture(paths: Paths, name: str) -> Path:
    red = paths.run_dir / f"{name}.red"
    (red / "files" / "src").mkdir(parents=True)
    (red / "files" / "src" / "a.txt").write_text("saved\n", encoding="utf-8")
    (red / "list").write_text("modified\tsrc/a.txt\n", encoding="utf-8")
    return red


def test_cmd_ask_does_not_restore_red_while_the_settle_lock_is_held(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    red = _red_fixture(paths, "w1")
    (paths.repo / "src" / "a.txt").write_text("worker\n", encoding="utf-8")
    lock = locks.settle_lock(paths.run_dir, "w1")
    lock.__enter__()
    started = threading.Event()
    results: list[str] = []
    errors: list[BaseException] = []

    def run() -> None:
        started.set()
        try:
            results.append(make_ask_call(paths, fake, "w1", "Q", "--no-wait"))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    assert started.wait(2)
    time.sleep(0.3)
    assert (red / "list").is_file()
    assert (paths.repo / "src" / "a.txt").read_text(encoding="utf-8") == "worker\n"
    lock.__exit__(None, None, None)
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert errors == []
    assert not red.exists()
    assert (paths.repo / "src" / "a.txt").read_text(encoding="utf-8") == "saved\n"
    assert "hd: restored 1 files from an interrupted red run" in results[0]


def test_cmd_ask_restores_an_abandoned_red_once(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    red = _red_fixture(paths, "w1")
    (paths.repo / "src" / "a.txt").write_text("worker\n", encoding="utf-8")
    output = make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert "hd: restored 1 files from an interrupted red run" in output
    assert not red.exists()
    assert (paths.repo / "src" / "a.txt").read_text(encoding="utf-8") == "saved\n"
    state.write_ask_end("w1", int(time.time()))
    fake.set_state("w1", "idle")
    second = make_ask_call(paths, fake, "w1", "Q2", "--no-wait")
    assert "restored" not in second


LOCK_HOLDER = """
import os
import time
from hdlib import locks

with locks.settle_lock(os.environ["LOCK_RUN_DIR"], "w1"):
    with open(os.environ["LOCK_READY"], "w") as handle:
        handle.write("ready")
    while not os.path.exists(os.environ["LOCK_RELEASE"]):
        time.sleep(0.01)
"""


def test_cmd_ask_waits_for_a_red_lock_held_by_another_process(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    red = _red_fixture(paths, "w1")
    (paths.repo / "src" / "a.txt").write_text("worker\n", encoding="utf-8")
    ready = paths.tmp / "lock.ready"
    release = paths.tmp / "lock.release"
    environment = dict(os.environ)
    environment.update(
        LOCK_RUN_DIR=str(paths.run_dir),
        LOCK_READY=str(ready),
        LOCK_RELEASE=str(release),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    holder = subprocess.Popen([sys.executable, "-c", LOCK_HOLDER], env=environment)
    started = threading.Event()
    results: list[str] = []
    errors: list[BaseException] = []

    def run() -> None:
        started.set()
        try:
            results.append(make_ask_call(paths, fake, "w1", "Q", "--no-wait"))
        except BaseException as error:  # noqa: BLE001 - surfaced below
            errors.append(error)

    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert ready.exists()
        thread = threading.Thread(target=run)
        thread.start()
        assert started.wait(2)
        time.sleep(0.3)
        assert holder.poll() is None
        assert (red / "list").is_file()
        assert (paths.repo / "src" / "a.txt").read_text(encoding="utf-8") == "worker\n"
        release.write_text("release\n", encoding="utf-8")
        assert holder.wait(timeout=10) == 0
        thread.join(timeout=10)
        assert not thread.is_alive()
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait()
        release.write_text("release\n", encoding="utf-8")
    assert errors == []
    assert not red.exists()
    assert (paths.repo / "src" / "a.txt").read_text(encoding="utf-8") == "saved\n"
    assert "hd: restored 1 files from an interrupted red run" in results[0]


def test_cmd_ask_publishes_a_reviewer_ask_before_releasing_the_review_lock(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "rv", role="reviewer")
    state.write_ask_end("rv", 1)
    observed: dict[str, Any] = {}
    original = gates.record_review_ask

    def callback(record: gates.ReviewAsk) -> None:
        descriptor = os.open(paths.run_root / ".review.flock", os.O_RDWR)
        try:
            with pytest.raises(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)
        observed["ledger"] = (paths.run_root / "reviews.jsonl").read_text(encoding="utf-8")
        observed["review_id"] = (paths.run_dir / "rv.review-id").read_text(encoding="utf-8")
        observed["ask_start"] = (paths.run_dir / "rv.ask-start").is_file()
        observed["ask_end"] = (paths.run_dir / "rv.ask-end").exists()
        observed["id"] = record.id

    def wrapper(*args: Any, **kwargs: Any) -> gates.ReviewAsk:
        kwargs["callback"] = callback
        return original(*args, **kwargs)

    monkeypatch.setattr(gates, "record_review_ask", wrapper)
    output = make_ask_call(paths, fake, "rv", "Review the change.", "--no-wait")
    assert output == "asked rv"
    assert observed["id"] == "r1"
    assert observed["ask_start"] is True
    assert observed["ask_end"] is False
    assert '"id":"r1"' in observed["ledger"]
    assert observed["review_id"].strip() == "r1"
    assert (paths.run_root / "reviews.jsonl").is_file()
    assert not state.exists("rv", "ask-end")


REVIEW_PANE_A = """
import os
import time
from hdlib import gates

def callback(record):
    with open(os.environ["REVIEW_READY"], "w") as handle:
        handle.write(record.id)
    while not os.path.exists(os.environ["REVIEW_RELEASE"]):
        time.sleep(0.01)

gates.record_review_ask(
    "rv",
    "/repo",
    "main",
    "a" * 40,
    "prov/m1",
    run_dir=os.environ["REVIEW_RUN_DIR"],
    run_root=os.environ["REVIEW_ROOT"],
    target="rv-a",
    now=1000,
    gate=lambda: None,
    callback=callback,
)
print("published")
"""

REVIEW_PANE_B = """
import os
from hdlib import gates
from hdlib.errors import HdError

def gate():
    return gates.check_review_gate(
        "rv",
        "/repo",
        "main",
        "a" * 40,
        "prov/m1",
        run_root=os.environ["REVIEW_ROOT"],
        alive=lambda _rd, _name: True,
    )

try:
    gates.record_review_ask(
        "rv",
        "/repo",
        "main",
        "a" * 40,
        "prov/m1",
        run_dir=os.environ["REVIEW_RUN_DIR"],
        run_root=os.environ["REVIEW_ROOT"],
        target="rv-b",
        now=1000,
        gate=gate,
    )
except HdError as error:
    print(f"REFUSED: {error}")
else:
    print("PUBLISHED")
"""


def test_review_admission_sees_another_panes_live_publication(
    paths: Paths,
) -> None:
    run_root = paths.run_root
    first = run_root / "p0"
    second = run_root / "p1"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / "rv.ask-end").write_text("1\n", encoding="utf-8")
    (second / "rv.ask-end").write_text("1\n", encoding="utf-8")
    ready = paths.tmp / "review.ready"
    release = paths.tmp / "review.release"
    environment = dict(os.environ)
    environment.update(
        REVIEW_ROOT=str(run_root),
        REVIEW_READY=str(ready),
        REVIEW_RELEASE=str(release),
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
    )
    environment["REVIEW_RUN_DIR"] = str(first)
    publisher = subprocess.Popen(
        [sys.executable, "-c", REVIEW_PANE_A],
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    second_environment = dict(environment)
    second_environment["REVIEW_RUN_DIR"] = str(second)
    contender: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 10
        while not ready.exists() and time.monotonic() < deadline:
            if publisher.poll() is not None:
                break
            time.sleep(0.01)
        assert ready.exists(), publisher.communicate(timeout=1)
        contender = subprocess.Popen(
            [sys.executable, "-c", REVIEW_PANE_B],
            env=second_environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        time.sleep(0.3)
        assert contender.poll() is None
        assert not (second / "rv.review-id").exists()
        release.write_text("release\n", encoding="utf-8")
        publisher_stdout, publisher_stderr = publisher.communicate(timeout=10)
        contender_stdout, contender_stderr = contender.communicate(timeout=10)
    finally:
        release.write_text("release\n", encoding="utf-8")
        for process in (publisher, contender):
            if process is not None and process.poll() is None:
                process.kill()
                process.wait()
    assert publisher.returncode == 0, publisher_stderr
    assert "published" in publisher_stdout
    assert contender.returncode == 0, contender_stderr
    assert "REFUSED" in contender_stdout
    assert "already reviewed" in contender_stdout
    ledger = (run_root / "reviews.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger) == 1
    assert not (second / "rv.review-id").exists()
    assert (second / "rv.ask-end").read_text(encoding="utf-8") == "1\n"
    assert not (first / "rv.ask-end").exists()


def test_worker_brief_rejects_stub_red_commands() -> None:
    with pytest.raises(HdError, match="Red command cannot be empty"):
        briefs.validate_worker_brief(VALID_BRIEF + "Red:\n", "test -f src/a.txt")
    with pytest.raises(HdError, match="Red must run a real verification command"):
        briefs.validate_worker_brief(VALID_BRIEF + "Red: `true`\n", "test -f src/a.txt")
    briefs.validate_worker_brief(VALID_BRIEF + "Red: `bash tests/fast.sh`\n", "test -f src/a.txt")
    briefs.validate_worker_brief(VALID_BRIEF + "Red: `skip`\n", "test -f src/a.txt")


def test_cmd_ask_timeout_prints_still_working_without_closing(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    fake.queue_result("w1", text="done\nSTATUS: done", delay=5.0)
    output = make_ask_call(paths, fake, "w1", "Q", "--timeout", "5")
    assert "STATUS: still_working" in output
    assert "w1 has not finished; continue with: hd wait w1" in output
    assert state.exists("w1", "ask-start")
    assert not state.exists("w1", "ask-end")


def test_cmd_ask_no_wait_rejected_prompt_closes_the_ask(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    fake.prompt_handler = lambda target, message, index: completed(
        stderr="agent_blocked", returncode=1
    )
    with pytest.raises(HdError, match="agent_blocked"):
        make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert state.exists("w1", "ask-end")


def test_cmd_ask_dispatch_stderr_denied_closes_the_ask(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    fake.prompt_handler = lambda target, message, index: completed(stderr="denied", returncode=1)
    with pytest.raises(HdError, match="denied"):
        make_ask_call(paths, fake, "w1", "Q")
    assert state.exists("w1", "ask-end")


def test_finish_retries_once_then_switches_to_the_fallback_model(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths.config.write_text(
        json.dumps(
            {
                "default": {"harness": "pi", "model": "prov/m1"},
                "slots": {
                    "worker": {
                        "harness": "pi",
                        "model": "prov/m1",
                        "fallback": [{"harness": "pi", "model": "prov/m2"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    bin_dir = paths.tmp / "bin"
    bin_dir.mkdir()
    pi = bin_dir / "pi"
    catalog = "provider model\nprov m1\nprov m2\n"
    pi.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({catalog!r})\n",
        encoding="utf-8",
    )
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    session = setup_agent(paths, fake)
    state.write_raw(
        "w1",
        "fallback",
        '[{"harness":"pi","model":"prov/m2","thinking":""}]\n',
    )
    out = paths.run_dir / "w1-01.md"
    out.write_text("partial\n", encoding="utf-8")
    (paths.run_dir / "w1-01.brief").write_text("Do the work.\n", encoding="utf-8")
    state.write_out("w1", str(out))
    write_session(session, pi_error("earlier 503"), pi_reply("continuing"), pi_error("overloaded"))

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 1:
            write_session(
                session, pi_error("earlier 503"), pi_reply("continuing"), pi_error("overloaded")
            )
        else:
            fresh = session.with_name("fresh.jsonl")
            write_session(fresh, pi_reply("fallback done\nSTATUS: done"))
            fake.workers["w1"].session_file = str(fresh)
        return completed()

    fake.prompt_handler = respond
    output = finish_agent(paths, fake)
    assert "--- fallback: prov/m1 → prov/m2: overloaded" in output
    assert "fallback done" in output
    assert len(fake.prompts) == 2
    assert state.read_tried("w1") == ["prov/m1"]
    assert state.read_tried_errors("w1") == ["overloaded"]
    assert state.read_model("w1") == "prov/m2"
    assert state.exists("w1", "ask-end")
    events = journal_events(paths)
    assert [event for event in events if event["event"] == "ask"][-1]["models"] == [
        "prov/m1",
        "prov/m2",
    ]
    assert events[-1]["provider_errors"] == ["earlier 503", "overloaded"]


def _claims_output(missing: int, wrong: int, found: int) -> str:
    lines: list[str] = []
    for index in range(missing):
        lines.append(f"- `src/missing-{index}.txt:1` — `quoted`")
    for _index in range(wrong):
        lines.append("- `src/lines.txt:1` — `l10`")
    if found:
        lines.append("ABSENT: `needle`")
    return "\n".join(lines) + "\n"


@pytest.mark.parametrize(
    ("missing", "wrong", "found", "prompts"),
    [
        (10, 10, 0, 0),
        (9, 11, 0, 1),
        (20, 0, 1, 1),
    ],
)
def test_claims_autofix_skip_boundary(
    paths: Paths,
    fake: FakeHerdr,
    missing: int,
    wrong: int,
    found: int,
    prompts: int,
) -> None:
    session = setup_agent(paths, fake, "sc", role="scout")
    lines_file = paths.repo / "src" / "lines.txt"
    lines_file.write_text("".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8")
    if found:
        (paths.repo / "src" / "needles.txt").write_text("needle\n", encoding="utf-8")
        git(paths.repo, "add", "-A")
        git(paths.repo, "commit", "-qm", "needles")
    out = paths.run_dir / "sc-01.md"
    out.write_text(_claims_output(missing, wrong, found), encoding="utf-8")
    state.write_out("sc", str(out))
    write_session(session, pi_reply("done\nSTATUS: done"))

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        out.write_text("STATUS: done\n", encoding="utf-8")
        write_session(session, pi_reply("fixed\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    output = finish_agent(paths, fake, "sc")
    assert len(fake.prompts) == prompts
    if prompts == 0:
        assert "--- autofix skipped: claims:" in output
        assert "--- autofix 1/2" not in output
    else:
        assert "--- autofix 1/2: claims: 20 not found" in output
        if found:
            assert "1 absent found" in output
        assert "--- autofix 2/2" not in output


def test_settle_ask_readonly_dirty_tree_checks_against_current_head(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake, "sc", role="scout")
    start_head = git(paths.repo, "rev-parse", "HEAD").strip()
    start_tree = git(paths.repo, "rev-parse", "HEAD^{tree}").strip()
    (paths.repo / "committed_a.py").write_text("a\n", encoding="utf-8")
    (paths.repo / "committed_b.py").write_text("b\n", encoding="utf-8")
    git(paths.repo, "add", "-A")
    git(paths.repo, "commit", "-qm", "external")
    (paths.repo / "scratch.txt").write_text("scratch\n", encoding="utf-8")
    write_session(session, pi_reply("done\nSTATUS: done"))
    out = paths.run_dir / "sc-01.md"
    out.write_text("done\nSTATUS: done\n", encoding="utf-8")
    state.write_out("sc", str(out))
    state.write_head("sc", start_head)
    state.write_base("sc", start_tree)
    state.write_scope("sc", ["src/a.txt"])
    settled = ask.settle_ask("sc", 600000, transport=client_of(fake))
    assert state.read_lines("sc", "changed") == ["scratch.txt"]
    assert state.read_lines("sc", "outside") == ["scratch.txt"]
    assert "checked uncommitted files against current HEAD" in settled.output
    assert state.read_autofix("sc") == 0


def test_settle_ask_records_recovered_errors_and_timing(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_error("overloaded"), pi_reply("STATUS: done"))
    state.write_ask_start("w1", 1700000000)
    state.write_submit_ts("w1", 1700000000)
    state.write_turn_start("w1", 1700000000)
    monkeypatch.setattr(ask, "time", Clock(1700000060))
    result = ask.settle_ask("w1", 600000, transport=client_of(fake))
    assert result.settled
    assert "--- timing: model=60s gates=0s provider_errors=1" in result.output
    assert state.read_reply_ts("w1") == 1700000060
    assert state.read_provider_errors("w1") == ["overloaded"]
    event = journal_events(paths)[-1]
    assert event["submit_ts"] == 1700000000
    assert event["reply_ts"] == 1700000060
    assert event["gate_end_ts"] == 1700000060
    assert event["provider_errors"] == ["overloaded"]
    assert event["ts"] == datetime.fromtimestamp(1700000060).astimezone().strftime(
        "%Y-%m-%dT%H:%M:%S%z"
    )


def test_settle_ask_redacts_credentials_in_recovered_provider_errors(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(
        session,
        pi_error("401: Invalid x-api-key: fake-review-key"),
        timestamped_reply("STATUS: done", iso_ts(105)),
    )
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    monkeypatch.setattr(ask, "time", Clock(160))
    safe = "401: Invalid x-api-key: [REDACTED]"
    result = finish_agent(paths, fake)
    assert "provider_errors=1" in result
    assert state.read_provider_errors("w1") == [safe]
    event = journal_events(paths)[-1]
    assert event["provider_errors"] == [safe]
    assert "fake-review-key" not in state.path("w1", "provider-errors").read_text(encoding="utf-8")
    assert "fake-review-key" not in (paths.run_root / "journal.jsonl").read_text(encoding="utf-8")


def test_settle_ask_preserves_multiline_provider_error_boundaries(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    error = "429 Too Many Requests\nRetry-After: 30"
    write_session(session, pi_error(error), timestamped_reply("STATUS: done", iso_ts(105)))
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    monkeypatch.setattr(ask, "time", Clock(160))
    result = finish_agent(paths, fake)
    assert "provider_errors=1" in result
    assert state.read_provider_errors("w1") == [error]
    assert journal_events(paths)[-1]["provider_errors"] == [error]


def test_cmd_ask_records_submit_at_dispatch_after_the_snapshot(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    clock = Clock(100)
    monkeypatch.setattr(ask, "time", clock)
    original = gitops.snapshot_tree

    def snapshot(*args: Any, **kwargs: Any) -> str:
        clock.now += 30
        return original(*args, **kwargs)

    dispatched_at: list[int] = []

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        dispatched_at.append(clock.now)
        clock.now += 5
        write_session(session, timestamped_reply("STATUS: done", iso_ts(135)))
        return completed()

    monkeypatch.setattr(gitops, "snapshot_tree", snapshot)
    fake.prompt_handler = respond
    make_ask_call(paths, fake, "w1", "Q")
    assert state.read_ask_start("w1") == 100
    assert state.read_submit_ts("w1") == 130
    assert state.read_turn_start("w1") is None
    assert dispatched_at == [130]


def test_settle_ask_uses_session_reply_time_instead_of_wait_time(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, timestamped_reply("STATUS: done", iso_ts(105)))
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    monkeypatch.setattr(ask, "time", Clock(160))
    result = finish_agent(paths, fake)
    assert "--- timing: model=5s gates=0s" in result
    assert state.read_reply_ts("w1") == 105
    assert state.read_model_s("w1") == 5
    assert state.read_gates_s("w1") == 0
    event = journal_events(paths)[-1]
    assert event["submit_ts"] == 100
    assert event["reply_ts"] == 105
    assert event["gate_end_ts"] == 160
    assert event["model_s"] == 5
    assert event["gates_s"] == 0


def test_settle_ask_accumulates_model_and_gate_time_across_autofix(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, timestamped_reply("STATUS: done", iso_ts(105)))
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    state.write_check("w1", "test -f fixed")
    clock = Clock(105)
    monkeypatch.setattr(ask, "time", clock)
    original = verify.run_check

    def run_check(*args: Any, **kwargs: Any) -> tuple[int, str]:
        clock.now += 30
        return original(*args, **kwargs)

    def fix(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        (paths.repo / "fixed").touch()
        clock.now += 5
        write_session(session, timestamped_reply("STATUS: done", iso_ts(140)))
        return completed()

    monkeypatch.setattr(verify, "run_check", run_check)
    fake.prompt_handler = fix
    result = finish_agent(paths, fake)
    assert "--- autofix 1/2" in result
    assert "--- timing: model=10s gates=60s" in result
    assert state.read_model_s("w1") == 10
    assert state.read_gates_s("w1") == 60
    assert state.read_turn_start("w1") is None
    event = journal_events(paths)[-1]
    assert event["model_s"] == 10
    assert event["gates_s"] == 60


def session_record(timestamp: int, message: dict[str, Any]) -> dict[str, Any]:
    return {"type": "message", "timestamp": iso_ts(timestamp), "message": message}


def user_record(timestamp: int) -> dict[str, Any]:
    return session_record(
        timestamp,
        {"role": "user", "content": [{"type": "text", "text": "fix the gate failure"}]},
    )


def tool_call_record(timestamp: int, text: str) -> dict[str, Any]:
    return session_record(
        timestamp,
        {
            "role": "assistant",
            "content": [
                {"type": "text", "text": text},
                {"type": "toolCall", "id": "c1", "name": "bash", "arguments": {}},
            ],
            "stopReason": "toolUse",
        },
    )


def tool_result_record(timestamp: int) -> dict[str, Any]:
    return session_record(
        timestamp,
        {
            "role": "toolResult",
            "toolCallId": "c1",
            "content": [{"type": "text", "text": "exit=1"}],
        },
    )


def settle_autofix_turn(
    paths: Paths,
    fake: FakeHerdr,
    monkeypatch: pytest.MonkeyPatch,
    *records: dict[str, Any],
    fix: bool,
) -> str:
    session = setup_agent(paths, fake)
    write_session(session, timestamped_reply("still broken\nSTATUS: done", iso_ts(105)))
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    state.write_check("w1", "test -f fixed")
    clock = Clock(105)
    monkeypatch.setattr(ask, "time", clock)
    original = verify.run_check

    def run_check(*args: Any, **kwargs: Any) -> tuple[int, str]:
        clock.now += 30
        return original(*args, **kwargs)

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if fix:
            (paths.repo / "fixed").touch()
        clock.now += 5
        append_session(session, user_record(128), *records)
        return completed()

    monkeypatch.setattr(verify, "run_check", run_check)
    fake.prompt_handler = respond
    return finish_agent(paths, fake)


@pytest.mark.parametrize("stop_reason", ["length", "stop"])
def test_settle_ask_empty_autofix_reply_fails_closed_with_terminal_time(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch, stop_reason: str
) -> None:
    result = settle_autofix_turn(
        paths,
        fake,
        monkeypatch,
        tool_call_record(132, "checking the gate output"),
        tool_result_record(135),
        session_record(
            140,
            {
                "role": "assistant",
                "content": [{"type": "thinking", "thinking": "still stuck"}],
                "stopReason": stop_reason,
            },
        ),
        fix=False,
    )
    assert "--- autofix 1/2" in result
    assert "STATUS: failed" in result
    assert "STATUS: done" not in result
    assert "still broken" not in result
    assert "checking the gate output" not in result
    assert "--- timing: model=10s gates=60s" in result
    assert state.read_reply_ts("w1") == 140
    assert state.read_model_s("w1") == 10
    event = journal_events(paths)[-1]
    assert event["status"] == "STATUS: failed"
    assert event["final_outcome"] == "fail"
    assert event["reply_ts"] == 140
    assert event["model_s"] == 10
    waited = finish_agent(paths, fake)
    assert "STATUS: failed" in waited
    assert "still broken" not in waited


def test_settle_ask_autofix_final_reply_wins_over_tool_commentary(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = settle_autofix_turn(
        paths,
        fake,
        monkeypatch,
        tool_call_record(132, "checking the gate output"),
        tool_result_record(135),
        timestamped_reply("fixed now\nSTATUS: done", iso_ts(140)),
        fix=True,
    )
    assert "--- autofix 1/2" in result
    assert "fixed now" in result
    assert "STATUS: done" in result
    assert "still broken" not in result
    assert "--- timing: model=10s gates=60s" in result
    assert state.read_reply_ts("w1") == 140
    assert state.read_model_s("w1") == 10
    event = journal_events(paths)[-1]
    assert event["status"] == "STATUS: done"
    assert event["final_outcome"] == "ok"
    assert event["reply_ts"] == 140
    assert event["model_s"] == 10


@pytest.mark.parametrize("stop_reason", ["length", "stop"])
def test_settle_ask_first_turn_whitespace_terminal_reply_fails_closed(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch, stop_reason: str
) -> None:
    session = setup_agent(paths, fake, "w1", role="reviewer")
    write_session(
        session,
        tool_call_record(103, "working\nSTATUS: done"),
        tool_result_record(106),
        session_record(
            110,
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "  \n"}],
                "stopReason": stop_reason,
            },
        ),
    )
    state.write_mark("w1", str(session), 0)
    state.write_review_id("w1", "r1")
    out = paths.run_dir / "w1-01.md"
    out.write_text("findings\n", encoding="utf-8")
    state.write_out("w1", str(out))
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    monkeypatch.setattr(ask, "time", Clock(160))
    result = finish_agent(paths, fake)
    assert "STATUS: failed" in result
    assert "STATUS: done" not in result
    assert "working" not in result
    assert "--- timing: model=10s gates=0s" in result
    assert state.read_reply_ts("w1") == 110
    assert state.read_model_s("w1") == 10
    assert not (paths.run_root / "review-done" / "r1").exists()
    event = journal_events(paths)[-1]
    assert event["status"] == "STATUS: failed"
    assert event["final_outcome"] == "fail"
    assert event["reply_ts"] == 110
    assert event["model_s"] == 10
    waited = finish_agent(paths, fake)
    assert "STATUS: failed" in waited
    assert "working" not in waited
    assert state.read_mark("w1") == (str(session), 0)


def test_repeated_wait_after_exhausted_provider_retry_reports_provider_error(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    err = pi_error("stream closed")
    err["timestamp"] = iso_ts(140)
    err["message"]["content"] = [{"type": "text", "text": "still fixing"}]
    result = settle_autofix_turn(paths, fake, monkeypatch, err, fix=False)
    assert "--- autofix 1/2" in result
    assert "STATUS: provider_error" in result
    event = journal_events(paths)[-1]
    assert event["status"] == "STATUS: provider_error"
    assert event["final_outcome"] == "provider_error"
    waited = finish_agent(paths, fake)
    assert "STATUS: provider_error" in waited
    assert "STATUS: done" not in waited
    assert "still broken" not in waited
    assert "still fixing" not in waited
    assert "stream closed" not in waited


def test_settle_ask_retry_excludes_idle_wait_before_redispatch(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    err = pi_error("overloaded")
    err["timestamp"] = iso_ts(105)
    write_session(session, err)
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    clock = Clock(160)
    monkeypatch.setattr(ask, "time", clock)

    def retry_reply(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        clock.now = 165
        write_session(session, err, timestamped_reply("STATUS: done", iso_ts(165)))
        return completed()

    fake.prompt_handler = retry_reply
    result = finish_agent(paths, fake)
    assert "--- timing: model=10s gates=0s provider_errors=1" in result
    assert state.read_model_s("w1") == 10


def test_settle_ask_model_time_is_idempotent_after_interrupted_gates(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, timestamped_reply("STATUS: done", iso_ts(105)))
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    state.write_check("w1", "true")
    monkeypatch.setattr(ask, "time", Clock(105))
    calls = 0

    def interrupted_once(*args: Any, **kwargs: Any) -> tuple[int, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise KeyboardInterrupt
        return 0, ""

    monkeypatch.setattr(verify, "run_check", interrupted_once)
    with pytest.raises(KeyboardInterrupt):
        ask.finish("w1", 600000, transport=client_of(fake))
    result = finish_agent(paths, fake)
    assert "--- timing: model=5s gates=0s" in result
    assert state.read_model_s("w1") == 5


def test_settle_ask_does_not_duplicate_archived_errors_when_fallback_brief_missing(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hdlib.config import FallbackEntry

    session = setup_agent(paths, fake)
    state.write_fallback(
        "w1",
        [FallbackEntry(harness="pi", model="prov/m2", thinking="max")],
    )
    state.touch_retried("w1")
    out_file = paths.run_dir / "w1-01.md"
    brief_file = paths.run_dir / "w1-01.brief"
    state.write_out("w1", str(out_file))
    write_session(session, pi_error("first"), pi_error("second"))
    with pytest.raises(HdError, match="cannot read"):
        ask.finish("w1", 600000, transport=client_of(fake))
    assert state.read_archived_provider_errors("w1") == []

    brief_file.write_text("do it\n", encoding="utf-8")
    new_session = paths.run_dir / "session-fallback.jsonl"

    def spawn_fallback(name: str, slot: str, **kwargs: Any) -> str:
        state.write_model(name, "prov/m2")
        fake.add_worker(name, session_file=str(new_session))
        return "spawned"

    def succeed(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(new_session, timestamped_reply("STATUS: done", iso_ts(110)))
        return completed()

    monkeypatch.setattr(spawn, "cmd_spawn", spawn_fallback)
    fake.prompt_handler = succeed
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    monkeypatch.setattr(ask, "time", Clock(110))
    result = finish_agent(paths, fake)
    assert "STATUS: done" in result
    assert journal_events(paths)[-1]["provider_errors"] == ["first", "second"]


def test_settle_ask_leaves_no_reply_unstamped(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    session.write_text("", encoding="utf-8")
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    monkeypatch.setattr(ask, "time", Clock(160))
    result = finish_agent(paths, fake)
    assert result.startswith("STATUS: no_reply")
    assert "--- timing:" not in result
    assert state.read_reply_ts("w1") is None
    assert journal_events(paths)[-1]["reply_ts"] is None


def test_needs_decision_claims_sends_one_autofix_round(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, "sc", role="scout")
    (paths.repo / "src" / "lines.txt").write_text(
        "".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8"
    )
    out = paths.run_dir / "sc-01.md"
    out.write_text("- `src/lines.txt:1` — `l10`\n", encoding="utf-8")
    state.write_out("sc", str(out))
    write_session(session, pi_reply("STATUS: needs_decision\nQUESTION: pick one"))

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        out.write_text("no findings\n", encoding="utf-8")
        write_session(session, pi_reply("STATUS: needs_decision\nQUESTION: pick one"))
        return completed()

    fake.prompt_handler = respond
    output = finish_agent(paths, fake, "sc")
    assert "--- autofix 1/2: claims: 1 not found" in output
    assert "STATUS: needs_decision" in output
    assert len(fake.prompts) == 1


def test_run_check_pre_cancelled_does_not_spawn(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = paths.tmp / "pre-cancel-marker"
    check = f"printf x > {marker}; sleep 1"
    verify.begin_cancellation()
    try:
        verify.note_cancellation(signal.SIGINT)
        with pytest.raises(SystemExit) as raised:
            verify.run_check(check, cwd=paths.repo)
        assert raised.value.code == 130
    finally:
        verify.end_cancellation()
    assert not marker.exists()


def test_run_check_cancelled_after_spawn_kills_the_process_group(
    paths: Paths, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = paths.tmp / "window-marker"
    shell_pid = paths.tmp / "window-shell.pid"
    child_pid = paths.tmp / "window-child.pid"
    check = f"echo $$ > {shell_pid}; printf x > {marker}; ( sleep 1 ) & echo $! > {child_pid}; wait"
    original = subprocess.Popen
    observed: dict[str, subprocess.Popen[str]] = {}

    class RacePopen(original):  # type: ignore[misc, valid-type]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            observed["process"] = self
            deadline = time.monotonic() + 5
            while not (marker.exists() and child_pid.exists()):
                if time.monotonic() > deadline:
                    raise TimeoutError("check process never started its child")
                if self.poll() is not None:
                    raise RuntimeError("check process exited before cancellation")
                time.sleep(0.01)
            verify.begin_cancellation()
            verify.note_cancellation(signal.SIGINT)

    monkeypatch.setattr(subprocess, "Popen", RacePopen)
    try:
        with pytest.raises(SystemExit) as raised:
            verify.run_check(check, cwd=paths.repo)
        assert raised.value.code == 130
    finally:
        verify.end_cancellation()
    assert observed["process"].poll() is not None
    pids = [int(shell_pid.read_text(encoding="utf-8")), int(child_pid.read_text(encoding="utf-8"))]
    deadline = time.monotonic() + 2
    while any(pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [pid for pid in pids if pid_alive(pid)] == []


def test_settle_ask_does_not_journal_after_cancellation_during_gates(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("done\nSTATUS: done"))
    original = gates.run_concurrent

    def cancel(*args: Any, **kwargs: Any) -> list[str]:
        verify.begin_cancellation()
        verify.note_cancellation(signal.SIGINT)
        return original(*args, **kwargs)

    monkeypatch.setattr(gates, "run_concurrent", cancel)
    try:
        with pytest.raises(SystemExit) as raised:
            ask.settle_ask("w1", 600000, transport=client_of(fake))
        assert raised.value.code == 130
    finally:
        verify.end_cancellation()
    assert not (paths.run_root / "journal.jsonl").exists()


def test_finish_leaves_a_blocked_agent_open_and_unjournaled(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, status="blocked")
    write_session(session, pi_reply("blocked\nSTATUS: done"))
    state.write_ask_start("w1", 100)
    output = finish_agent(paths, fake)
    assert output.startswith("STATUS: blocked_ui")
    assert "--- screen tail:" in output
    assert not state.exists("w1", "ask-end")
    assert not (paths.run_root / "journal.jsonl").exists()


def test_cmd_ask_skeptic_slot_skips_the_review_ledger(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, "sk", role="reviewer")
    state.write_slot("sk", "skeptic")

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("No findings.\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    output = make_ask_call(paths, fake, "sk", "Review the diff.")
    assert "STATUS: done" in output
    assert not state.exists("sk", "review-id")
    assert not (paths.run_root / "reviews.jsonl").exists()


def test_cmd_ask_advisor_skips_the_review_ledger(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake, "adv", role="advisor")

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, *[pi_reply("Advice.\nSTATUS: done")] * index)
        return completed()

    fake.prompt_handler = respond
    assert "STATUS: done" in make_ask_call(paths, fake, "adv", "Advise on option A.")
    assert "STATUS: done" in make_ask_call(paths, fake, "adv", "Advise on option B at HEAD.")
    assert not state.exists("adv", "review-id")
    assert not (paths.run_root / "reviews.jsonl").exists()


def test_advisor_slot_keeps_the_readonly_check_refusal(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "adv", role="advisor")
    with pytest.raises(HdError, match="not allowed for read-only role advisor"):
        make_ask_call(paths, fake, "adv", "Advise on the fork.\nCheck: `true`")
    assert fake.prompts == []


def test_skeptic_slot_keeps_the_readonly_check_refusal(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake, "sk", role="reviewer")
    state.write_slot("sk", "skeptic")
    with pytest.raises(HdError, match="not allowed for read-only role reviewer"):
        make_ask_call(paths, fake, "sk", "Review the diff.\nCheck: `true`")
    assert fake.prompts == []


def _wait_setup(
    paths: Paths,
    fake: FakeHerdr,
    name: str,
    *,
    text: str = "",
    delay: float = 0.0,
    status: str = "done",
    error: str | None = None,
) -> None:
    session = setup_agent(paths, fake, name)
    body = text or f"ready {name}\nSTATUS: done"
    write_session(session, pi_reply(body))
    turn_id = fake.queue_pending(name, text=body, status=status, error=error, delay=delay)
    state.write_turn_id(name, turn_id)
    state.write_ask_start(name, 100)


def test_cmd_wait_runs_the_batch_and_settles_in_order(paths: Paths, fake: FakeHerdr) -> None:
    _wait_setup(paths, fake, "a", delay=0.2)
    _wait_setup(paths, fake, "b", delay=0.0)
    output = wait.cmd_wait(["a", "b"], client_of(fake))
    assert output.index("=== a ===") < output.index("=== b ===")
    assert "ready a" in output
    assert "ready b" in output
    assert state.exists("a", "ask-end")
    assert state.exists("b", "ask-end")
    assert sorted(name for name, _turn in fake.acks) == ["a", "b"]


def test_cmd_wait_any_settles_the_first_finish_and_cancels_only_local_handles(
    paths: Paths, fake: FakeHerdr
) -> None:
    _wait_setup(paths, fake, "a", delay=5.0)
    _wait_setup(paths, fake, "b", delay=0.0)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake))
    assert output.startswith("=== b ===\n")
    assert "ready b\nSTATUS: done" in output
    assert output.endswith("--- still_working: a")
    assert "=== a ===" not in output
    assert "a" in fake.cancelled_handles
    assert fake.aborts == []
    assert fake.stops == []
    assert ("b", 1) in fake.acks
    assert ("a", 1) in fake.pending
    assert not state.exists("a", "ask-end")


def test_cmd_wait_any_streaming_loser_then_resume_settles_once(
    paths: Paths, fake: FakeHerdr
) -> None:
    _wait_setup(paths, fake, "a", delay=0.0)
    _wait_setup(paths, fake, "b", delay=0.4)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake))
    assert output.startswith("=== a ===\n")
    assert output.endswith("--- still_working: b")
    waited = wait.cmd_wait(["b"], client_of(fake))
    assert "ready b" in waited.output if hasattr(waited, "output") else "ready b" in waited
    assert fake.acks.count(("b", 1)) == 1
    assert len([e for e in journal_events(paths) if e["name"] == "b"]) == 1


def test_cmd_wait_any_falls_back_to_the_batch_verdict(paths: Paths, fake: FakeHerdr) -> None:
    _wait_setup(paths, fake, "a", delay=5.0)
    _wait_setup(paths, fake, "b", delay=5.0)
    output = wait.cmd_wait(["--any", "a", "b", "--timeout", "200"], client_of(fake))
    assert output.count("=== a ===") == 1
    assert output.count("=== b ===") == 1
    assert output.count("STATUS: still_working") == 2
    assert "--- still_working:" not in output
    assert fake.aborts == []


def test_cmd_wait_any_with_one_name_delegates_to_wait_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, int]] = []

    def fake_wait_one(
        name: str,
        timeout: int,
        *,
        transport: WorkerTransport,
        deadline: float | None = None,
    ) -> str:
        seen.append((name, timeout))
        return f"single {name}"

    monkeypatch.setattr(wait, "wait_one", fake_wait_one)
    client = cast(WorkerTransport, object())
    assert wait.cmd_wait(["--any", "a", "--timeout", "1000"], client) == "single a"
    assert seen == [("a", 1000)]


def test_cmd_wait_any_both_ready_simultaneously_returns_both_without_footer(
    paths: Paths, fake: FakeHerdr
) -> None:
    _wait_setup(paths, fake, "a", delay=0.0)
    _wait_setup(paths, fake, "b", delay=0.0)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake))
    assert "=== a ===" in output
    assert "=== b ===" in output
    assert "--- still_working:" not in output
    assert state.exists("a", "ask-end")
    assert state.exists("b", "ask-end")
    assert fake.aborts == []


def test_cmd_wait_any_keeps_an_autofix_timeout_winner_in_still_working_footer(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wait_setup(paths, fake, "a", delay=0.0)
    _wait_setup(paths, fake, "b", delay=5.0)

    def fake_finish(
        name: str,
        timeout: int,
        *,
        transport: WorkerTransport,
        deadline: float | None = None,
        turn: TurnResult | None = None,
        expected_ask_id: str | None = None,
    ) -> str:
        return "STATUS: still_working\nctx=10k elapsed=1s\na was sent an autofix round"

    monkeypatch.setattr(wait, "finish", fake_finish)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake))
    assert "=== a ===" in output
    assert output.endswith("--- still_working: a b")


def test_cmd_wait_isolates_a_broken_agent_and_returns_one(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    _wait_setup(paths, fake, "a")
    _wait_setup(paths, fake, "b")
    # Break a by removing its session file and clearing its queued turn so
    # settlement must resolve it from the (missing) session.
    fake.pending.pop(("a", 1), None)
    fake.set_probe("a", "dead")
    state.remove("a", "turn-id")
    Path(state.read_session("a") or fake.workers["a"].session_file or "").unlink(missing_ok=True)
    with pytest.raises(SystemExit) as raised:
        wait.cmd_wait(["a", "b"], client_of(fake))
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert "=== a ===" in captured.out
    assert "=== b ===" in captured.out
    assert "ready b" in captured.out
    assert "no session file for a" in captured.err
    assert state.exists("b", "ask-end")


def test_cmd_wait_isolates_a_non_hd_error_and_settles_the_next_agent(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    _wait_setup(paths, fake, "a")
    _wait_setup(paths, fake, "b")
    state.write_cwd("a", str(paths.tmp / "deleted-cwd"))
    state.write_check("a", "true")
    with pytest.raises(SystemExit) as raised:
        wait.cmd_wait(["a", "b"], client_of(fake))
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert "=== a ===" in captured.out
    assert "=== b ===" in captured.out
    assert "ready b" in captured.out
    assert "hd:" in captured.err
    assert "deleted-cwd" in captured.err
    assert state.exists("b", "ask-end")
    assert not state.exists("a", "ask-end")
    assert [event["name"] for event in journal_events(paths)] == ["b"]


def test_cmd_wait_rejects_duplicate_agent_names(paths: Paths, fake: FakeHerdr) -> None:
    with pytest.raises(HdError, match="duplicate agent name in wait: a"):
        wait.cmd_wait(["a", "a"], client_of(fake))


WAIT_FAKE_HELPER = """
import json
import os
import sys
from pathlib import Path

from conftest import FakeTransport
from hdlib import state
from hdlib.wait import cmd_wait

transport = FakeTransport()
delay = float(os.environ.get("PENDING_DELAY", "30"))
mode = os.environ.get("WAIT_MODE", "single")
names = ["a"] if mode == "single" else ["a", "b"]
for name in names:
    transport.add_worker(name)
    turn_id = transport.queue_pending(name, delay=delay)
    state.write_turn_id(name, turn_id)
    state.write_ask_start(name, 100)
Path(os.environ["MARKER"]).write_text("ready")
code = 0
try:
    cmd_wait([*names, "--timeout", "60000"], transport)
except SystemExit as error:
    code = error.code if isinstance(error.code, int) else 1
finally:
    result_path = os.environ.get("RESULT_FILE")
    if result_path:
        with open(result_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "code": code,
                    "alive": {
                        name: transport.probe(state.path(name, "role").parent, name)
                        for name in names
                    },
                    "acks": list(transport.acks),
                    "aborts": list(transport.aborts),
                },
                handle,
            )
raise SystemExit(code)
"""


def _wait_helper_env(paths: Paths, marker: Path, result_file: Path, mode: str) -> dict[str, str]:
    environment = dict(os.environ)
    skill_dir = Path(__file__).resolve().parents[1]
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = (
        str(skill_dir)
        + os.pathsep
        + str(skill_dir / "tests")
        + (os.pathsep + existing if existing else "")
    )
    environment["MARKER"] = str(marker)
    environment["RESULT_FILE"] = str(result_file)
    environment["WAIT_MODE"] = mode
    return environment


@pytest.mark.parametrize(
    ("signum", "code"),
    [
        (signal.SIGTERM, 143),
        (signal.SIGINT, 130),
        (signal.SIGHUP, 129),
    ],
)
def test_single_wait_signal_exits_without_touching_the_worker(
    paths: Paths, signum: int, code: int
) -> None:
    marker = paths.tmp / f"single-ready-{signum}"
    result_file = paths.tmp / f"single-result-{signum}.json"
    process = subprocess.Popen(
        [sys.executable, "-c", WAIT_FAKE_HELPER],
        env=_wait_helper_env(paths, marker, result_file, "single"),
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not marker.exists():
            if process.poll() is not None:
                pytest.fail(f"single wait helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert marker.exists()
        time.sleep(0.3)
        started = time.monotonic()
        process.send_signal(signum)
        exit_code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert exit_code == code
    assert time.monotonic() - started < 3.0
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert result["code"] == code
    assert result["alive"] == {"a": "alive"}
    assert result["acks"] == []
    assert result["aborts"] == []


def test_sigterm_cancels_parallel_wait_without_stopping_workers(paths: Paths) -> None:
    marker = paths.tmp / "batch-ready"
    result_file = paths.tmp / "batch-result.json"
    process = subprocess.Popen(
        [sys.executable, "-c", WAIT_FAKE_HELPER],
        env=_wait_helper_env(paths, marker, result_file, "batch"),
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not marker.exists():
            if process.poll() is not None:
                pytest.fail(f"wait helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert marker.exists()
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        exit_code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert exit_code == 143
    assert time.monotonic() - started < 3.0
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert result["alive"] == {"a": "alive", "b": "alive"}
    assert result["aborts"] == []


SIGNAL_LOCK_HELPER = """
import os
import signal
from hdlib import wait

stop = {"code": 0}
previous = wait._install_handlers(stop)
try:
    os.kill(os.getpid(), signal.SIGTERM)
    print(stop["code"])
finally:
    wait._restore_handlers(previous)
"""


def test_signal_handler_records_stop_without_a_handle_lock(paths: Paths) -> None:
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    try:
        completed_process = subprocess.run(
            [sys.executable, "-c", SIGNAL_LOCK_HELPER],
            env=environment,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("signal handler blocked")
    assert completed_process.returncode == 0, completed_process.stderr
    assert completed_process.stdout.strip() == "143"


SETTLE_CANCEL_HELPER = """
import json
import os
import signal
from conftest import FakeTransport
from hdlib import state
from hdlib.wait import cmd_wait

transport = FakeTransport()
for name in ("a", "b"):
    transport.add_worker(name, session_file=os.environ["SESSION_FILE"])
    turn_id = transport.queue_pending(name, text="done\\nSTATUS: done")
    state.write_turn_id(name, turn_id)
code = 0
signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
expected = {signum: signal.getsignal(signum) for signum in signals}
try:
    cmd_wait(["a", "b", "--timeout", "60000"], transport)
except SystemExit as error:
    code = error.code if isinstance(error.code, int) else 1
finally:
    restored = all(signal.getsignal(signum) is expected[signum] for signum in signals)
    with open(os.environ["RESULT_FILE"], "w", encoding="utf-8") as handle:
        json.dump({"code": code, "restored": restored}, handle)
raise SystemExit(code)
"""

LONG_CHECK = """#!/usr/bin/env bash
set -u
printf started > "$1"
( trap '' INT TERM HUP; sleep 30 ) &
printf '%s\\n' "$!" > "$2"
wait
"""


def test_signal_during_settlement_check_aborts_without_autofix(
    paths: Paths,
) -> None:
    session = paths.tmp / "settle-session.jsonl"
    write_session(session, pi_reply("done\nSTATUS: done"))
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    for name in ("a", "b"):
        state.write_role(name, "worker")
        state.write_slot(name, "worker")
        state.write_kind(name, "pi")
        state.write_model(name, "prov/m1")
        state.write_cwd(name, str(paths.repo))
        state.write_raw(name, "fallback", "[]\n")
    marker = paths.tmp / "check.started"
    check_child = paths.tmp / "check-child.pid"
    script = paths.tmp / "long-check.sh"
    script.write_text(LONG_CHECK, encoding="utf-8")
    script.chmod(0o755)
    state.write_check("a", f"{script} {marker} {check_child}")
    result_file = paths.tmp / "settle-result.json"
    environment = dict(os.environ)
    skill_dir = Path(__file__).resolve().parents[1]
    environment["PYTHONPATH"] = str(skill_dir) + os.pathsep + str(skill_dir / "tests")
    environment["SESSION_FILE"] = str(session)
    environment["RESULT_FILE"] = str(result_file)
    process = subprocess.Popen(
        [sys.executable, "-c", SETTLE_CANCEL_HELPER],
        env=environment,
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if marker.exists() and check_child.exists():
                break
            if process.poll() is not None:
                pytest.fail(f"settlement helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert marker.exists()
        assert check_child.exists()
        started = time.monotonic()
        process.send_signal(signal.SIGINT)
        exit_code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert time.monotonic() - started < 5.0
    assert exit_code == 130
    result = json.loads(result_file.read_text(encoding="utf-8"))
    assert result == {"code": 130, "restored": True}
    assert not state.exists("a", "ask-end")
    assert not state.exists("b", "ask-end")
    assert not state.exists("a", "autofix")
    assert not (paths.run_root / "journal.jsonl").exists()
    child = int(check_child.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while pid_alive(child) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not pid_alive(child)


RED_CANCEL_HELPER = """
import json
import os
from hdlib import verify

code = 0
verify.begin_cancellation()
try:
    verify.run_red(
        os.environ["CHECK"],
        cwd=os.environ["REPO"],
        red=os.environ["RED"],
        base=os.environ["BASE"],
        changed=["tests/check.sh", "src/impl.txt"],
        check_exit="0",
        done=True,
        out_path=os.environ["RED_OUT"],
        exit_path=os.environ["RED_EXIT"],
    )
except SystemExit as error:
    code = error.code if isinstance(error.code, int) else 1
finally:
    verify.end_cancellation()
    with open(os.environ["RESULT_FILE"], "w") as handle:
        json.dump({"code": code}, handle)
raise SystemExit(code)
"""


def test_signal_during_red_check_restores_and_propagates(paths: Paths) -> None:
    (paths.repo / "tests").mkdir(exist_ok=True)
    (paths.repo / "src" / "impl.txt").write_text("base\n", encoding="utf-8")
    (paths.repo / "tests" / "check.sh").write_text("true\n", encoding="utf-8")
    git(paths.repo, "add", "-A")
    git(paths.repo, "commit", "-qm", "red base")
    base = git(paths.repo, "rev-parse", "HEAD").strip()
    (paths.repo / "src" / "impl.txt").write_text("worker\n", encoding="utf-8")
    (paths.repo / "tests" / "check.sh").write_text("worker check\n", encoding="utf-8")
    marker = paths.tmp / "red-check.started"
    check_child = paths.tmp / "red-check-child.pid"
    script = paths.tmp / "long-red-check.sh"
    script.write_text(LONG_CHECK, encoding="utf-8")
    script.chmod(0o755)
    red = paths.tmp / "w1.red"
    result_file = paths.tmp / "red-result.json"
    environment = dict(os.environ)
    environment.update(
        PYTHONPATH=str(Path(__file__).resolve().parents[1]),
        CHECK=f"{script} {marker} {check_child}",
        REPO=str(paths.repo),
        RED=str(red),
        BASE=base,
        RED_OUT=str(paths.tmp / "w1.red-out"),
        RED_EXIT=str(paths.tmp / "w1.red-exit"),
        RESULT_FILE=str(result_file),
    )
    process = subprocess.Popen(
        [sys.executable, "-c", RED_CANCEL_HELPER],
        env=environment,
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if marker.exists() and check_child.exists():
                break
            if process.poll() is not None:
                pytest.fail(f"red helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert marker.exists()
        assert check_child.exists()
        process.send_signal(signal.SIGINT)
        exit_code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert exit_code == 130
    assert json.loads(result_file.read_text(encoding="utf-8")) == {"code": 130}
    assert (paths.repo / "src" / "impl.txt").read_text(encoding="utf-8") == "worker\n"
    assert (paths.repo / "tests" / "check.sh").read_text(encoding="utf-8") == "worker check\n"
    assert not red.exists()
    assert not (paths.tmp / "w1.red-exit").exists()
    child = int(check_child.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 2
    while pid_alive(child) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not pid_alive(child)


def test_cli_dispatches_ask_and_wait_to_the_default_implementations(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    session = setup_agent(paths, fake)

    def reply(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = reply
    cli.main(
        ["ask", "w1", "hi", "--no-wait"],
        transport=client_of(fake),
    )
    assert capsys.readouterr().out == "asked w1\n"
    assert state.exists("w1", "ask-start")
    cli.main(["wait", "w1"], transport=client_of(fake))
    captured = capsys.readouterr()
    assert "done" in captured.out
    assert "ctx=" in captured.out
    assert "=== w1 ===" not in captured.out
    assert state.exists("w1", "ask-end")


def test_fallback_refusal_rejects_retired_saved_harness_before_holder_stop(
    paths: Paths, fake: FakeHerdr
) -> None:
    paths.config.write_text(
        json.dumps({"default": {"harness": "pi", "model": "prov/m1"}}),
        encoding="utf-8",
    )
    setup_agent(paths, fake)
    state.write_raw(
        "w1",
        "fallback",
        '[{"harness":"codex","model":"old","thinking":""}]\n',
    )
    refusal = ask._fallback_refusal("w1")
    assert refusal
    assert '"codex"' in refusal
    assert '"pi"' in refusal
    assert fake.stops == []
    with pytest.raises(HdError, match="codex"):
        ask._fallback_switch_inner("w1", "provider failed", transport=client_of(fake))
    assert fake.stops == []


def test_fallback_refusal_rejects_config_drift_before_holder_stop(
    paths: Paths, fake: FakeHerdr
) -> None:
    paths.config.write_text(
        json.dumps(
            {
                "default": {"harness": "pi", "model": "prov/m1"},
                "slots": {
                    "worker": {
                        "harness": "pi",
                        "model": "prov/m1",
                        "fallback": [{"harness": "codex", "model": "gpt-x"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    setup_agent(paths, fake)
    state.write_raw(
        "w1",
        "fallback",
        '[{"harness":"pi","model":"prov/m2","thinking":""}]\n',
    )
    refusal = ask._fallback_refusal("w1")
    assert refusal
    assert '"codex"' in refusal
    assert '"pi"' in refusal
    assert fake.stops == []
    with pytest.raises(HdError, match="codex"):
        ask._fallback_switch_inner("w1", "provider failed", transport=client_of(fake))
    assert fake.stops == []


def test_settle_expired_deadline_provider_does_not_ack_or_retry(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_error("overloaded"))
    result = ask.settle_ask("w1", 1000, transport=client_of(fake), deadline=time.monotonic() - 1)
    assert result.output.startswith("STATUS: still_working")
    assert not result.settled
    assert fake.acks == []
    assert fake.prompts == []
    assert not state.retried("w1")


def test_settle_expired_deadline_fallback_does_not_ack_or_switch(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)
    state.touch_retried("w1")
    state.write_raw("w1", "fallback", '[{"harness":"pi","model":"prov/m2","thinking":""}]\n')
    out = paths.run_dir / "w1-01.md"
    out.write_text("partial\n", encoding="utf-8")
    (paths.run_dir / "w1-01.brief").write_text("Do the work.\n", encoding="utf-8")
    state.write_out("w1", str(out))
    write_session(session, pi_error("overloaded"))
    result = ask.settle_ask("w1", 1000, transport=client_of(fake), deadline=time.monotonic() - 1)
    assert result.output.startswith("STATUS: still_working")
    assert fake.acks == []
    assert fake.prompts == []
    assert fake.stops == []
    assert state.read_archived_provider_errors("w1") == []


def test_settle_deadline_during_check_does_not_ack_or_autofix(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("done\nSTATUS: done"))
    state.write_check("w1", "sleep 5; true")
    result = ask.settle_ask("w1", 1000, transport=client_of(fake), deadline=time.monotonic() + 0.3)
    assert result.output.startswith("STATUS: still_working")
    assert not result.settled
    assert fake.acks == []
    assert fake.prompts == []
    assert state.read_autofix("w1") == 0
    assert not (paths.run_root / "journal.jsonl").exists()


def test_cmd_wait_batch_timeout_not_multiplied_by_handles(paths: Paths, fake: FakeHerdr) -> None:
    names = [f"s{index}" for index in range(12)]
    for name in names:
        _wait_setup(paths, fake, name, delay=10.0)
    started = time.monotonic()
    output = wait.cmd_wait([*names, "--timeout", "100"], client_of(fake))
    elapsed = time.monotonic() - started
    assert elapsed < 0.45
    assert output.count("STATUS: still_working") == 12


def test_cmd_wait_any_initially_settled_wins_immediately(paths: Paths, fake: FakeHerdr) -> None:
    session_a = setup_agent(paths, fake, "a")
    write_session(session_a, pi_reply("ready a\nSTATUS: done"))
    state.write_ask_start("a", 100)
    state.write_ask_end("a", 101)
    _wait_setup(paths, fake, "b", delay=10.0)
    started = time.monotonic()
    output = wait.cmd_wait(["--any", "a", "b", "--timeout", "5000"], client_of(fake))
    elapsed = time.monotonic() - started
    assert elapsed < 2.0
    assert "=== a ===" in output
    assert "ready a" in output
    assert "=== b ===" not in output
    assert output.endswith("--- still_working: b")


def test_cmd_wait_any_drains_peer_ready_during_winner_settlement(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wait_setup(paths, fake, "a", delay=0.0)
    b_turn = None
    _wait_setup(paths, fake, "b", delay=10.0)
    b_turn = state.read_turn_id("b")
    original_finish = ask.finish
    flipped = False

    def finish_wrapper(
        name: str,
        timeout: int,
        *,
        transport: Any,
        deadline: float | None = None,
        turn: Any = None,
        expected_ask_id: str | None = None,
    ) -> str:
        nonlocal flipped
        result = original_finish(
            name,
            timeout,
            transport=transport,
            deadline=deadline,
            turn=turn,
            expected_ask_id=expected_ask_id,
        )
        if name == "a" and not flipped:
            flipped = True
            assert b_turn is not None
            fake.ready_at[("b", b_turn)] = 0.0
        return result

    monkeypatch.setattr(wait, "finish", finish_wrapper)
    output = wait.cmd_wait(["--any", "a", "b", "--timeout", "5000"], client_of(fake))
    assert flipped
    assert "=== a ===" in output
    assert "=== b ===" in output
    assert "ready b" in output
    assert "--- still_working:" not in output
    assert state.exists("a", "ask-end")
    assert state.exists("b", "ask-end")


def test_cmd_wait_missing_name_does_not_spin(paths: Paths, fake: FakeHerdr) -> None:
    started_cpu = time.process_time()
    started_wall = time.monotonic()
    output = wait.cmd_wait(["nosuch", "--timeout", "150"], client_of(fake))
    wall = time.monotonic() - started_wall
    cpu = time.process_time() - started_cpu
    assert "STATUS: still_working" in output
    assert wall >= 0.14
    assert cpu < 0.08


def test_wait_one_missing_name_does_not_spin(paths: Paths, fake: FakeHerdr) -> None:
    started_cpu = time.process_time()
    output = wait.wait_one("nosuch", 150, transport=client_of(fake))
    cpu = time.process_time() - started_cpu
    assert "STATUS: still_working" in output
    assert cpu < 0.08


def test_settle_slow_error_ts_expiry_does_not_count_retry(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_error("overloaded"))

    def slow_error_ts(name: str, transport: Any) -> int:
        time.sleep(0.15)
        return int(time.time())

    original_error_ts = ask._error_ts
    monkeypatch.setattr(ask, "_error_ts", slow_error_ts)
    result = ask.settle_ask("w1", 1000, transport=client_of(fake), deadline=time.monotonic() + 0.05)
    assert result.output.startswith("STATUS: still_working")
    assert not state.retried("w1")
    assert fake.acks == []
    assert fake.prompts == []

    monkeypatch.setattr(ask, "_error_ts", original_error_ts)

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    settled = ask.settle_ask("w1", 600000, transport=client_of(fake))
    assert settled.settled
    assert state.retried("w1")
    assert len(fake.prompts) == 1


def test_settle_slow_ack_autofix_pending_resumes_on_wait(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    slow_ack_done = False
    original_ack = fake.ack_turn

    def slow_ack(run_dir_arg: Any, name: str, turn_id: int) -> None:
        nonlocal slow_ack_done
        if not slow_ack_done:
            slow_ack_done = True
            time.sleep(1.0)
        original_ack(run_dir_arg, name, turn_id)

    monkeypatch.setattr(fake, "ack_turn", slow_ack)

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 1:
            write_session(session, pi_reply("did it\nSTATUS: done"))
        else:
            (paths.repo / "src" / "missing.txt").write_text("x\n", encoding="utf-8")
            write_session(session, pi_reply("fixed\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    first = make_ask_call(
        paths, fake, "w1", "Do the work.\nCheck: `test -f src/missing.txt`", "--timeout", "800"
    )
    assert "STATUS: still_working" in first
    assert len(fake.prompts) == 1
    assert state.read_autofix("w1") == 0
    assert state.read_pending("w1") is not None
    assert not state.exists("w1", "ask-end")

    waited = wait.cmd_wait(["w1"], client_of(fake))
    assert "--- autofix 1/2" in waited
    assert "fixed" in waited
    assert len(fake.prompts) == 2
    assert state.read_autofix("w1") == 1
    assert state.read_pending("w1") is None
    assert state.exists("w1", "ask-end")


def test_settle_fallback_expiry_during_spawn_resumes_pending_prompt(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths.config.write_text(
        json.dumps(
            {
                "default": {"harness": "pi", "model": "prov/m1"},
                "slots": {
                    "worker": {
                        "harness": "pi",
                        "model": "prov/m1",
                        "fallback": [{"harness": "pi", "model": "prov/m2"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    bin_dir = paths.tmp / "bin"
    bin_dir.mkdir()
    pi = bin_dir / "pi"
    pi.write_text(
        f"#!{sys.executable}\nimport sys\n"
        "sys.stdout.write('provider model\\nprov m1\\nprov m2\\n')\n",
        encoding="utf-8",
    )
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    session = setup_agent(paths, fake)
    state.touch_retried("w1")
    state.write_raw("w1", "fallback", '[{"harness":"pi","model":"prov/m2","thinking":""}]\n')
    out = paths.run_dir / "w1-01.md"
    out.write_text("partial\n", encoding="utf-8")
    (paths.run_dir / "w1-01.brief").write_text("Do the work.\n", encoding="utf-8")
    state.write_out("w1", str(out))
    write_session(session, pi_error("overloaded"))

    original_spawn = fake.spawn

    def slow_spawn(launch: Any) -> Any:
        status = original_spawn(launch)
        time.sleep(0.4)
        return status

    monkeypatch.setattr(fake, "spawn", slow_spawn)
    result = ask.settle_ask("w1", 1000, transport=client_of(fake), deadline=time.monotonic() + 0.25)
    assert result.output.startswith("STATUS: still_working")
    assert fake.prompts == []
    pending = state.read_pending("w1")
    assert pending is not None and pending["kind"] == "fallback"
    assert pending["data"]["phase"] == "prompt"

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        current_session = Path(fake.workers["w1"].session_file or str(session))
        write_session(current_session, pi_reply("fallback done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    waited = wait.cmd_wait(["w1"], client_of(fake))
    assert "--- fallback: prov/m1 → prov/m2: overloaded" in waited
    assert "STATUS: done" in waited
    assert "no_reply" not in waited
    assert len(fake.prompts) == 1
    assert state.read_pending("w1") is None
    assert state.read_model("w1") == "prov/m2"


def test_wait_keeps_dispatch_in_progress_ask_pending(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)

    def publish() -> None:
        time.sleep(0.02)
        state.write_ask_start("w1", int(time.time()))
        time.sleep(0.23)
        turn_id = fake.queue_pending("w1", delay=10.0)
        state.write_turn_id("w1", turn_id)

    publisher = threading.Thread(target=publish, daemon=True)
    publisher.start()
    result = wait.wait_one("w1", 150, transport=client_of(fake))
    publisher.join(timeout=5)
    assert result.startswith("STATUS: still_working")
    assert "no_reply" not in result
    assert not state.exists("w1", "ask-end")

    fake.ready_at[("w1", 1)] = 0.0
    settled = wait.wait_one("w1", 5000, transport=client_of(fake))
    assert "STATUS: done" in settled
    assert state.exists("w1", "ask-end")


def test_review_f5_settle_cancelled_bounds_progress_by_deadline(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    import hdlib.progress as progress_module

    setup_agent(paths, fake)
    turn = TurnResult(
        turn_id=1,
        generation=1,
        status="cancelled",
        text="",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
    )

    def slow_run(
        args: list[str],
        env_var: str,
        value: str,
        timeout_s: float | None = None,
        base: Any = None,
    ) -> tuple[int, str, str]:
        time.sleep(min(0.35, timeout_s) if timeout_s is not None else 0.35)
        return 0, "", ""

    monkeypatch.setattr(progress_module, "_run_sheprd", slow_run)
    started = time.monotonic()
    result = ask.settle_ask(
        "w1", 100, transport=client_of(fake), deadline=time.monotonic() + 0.1, turn=turn
    )
    elapsed = time.monotonic() - started
    assert result == ask.Settlement("STATUS: cancelled", True)
    assert elapsed < 0.25


def test_journal_timeout_caps_by_deadline() -> None:
    assert ask._journal_timeout(None) is None
    assert ask._journal_timeout(time.monotonic() + 100) == locks.JOURNAL_TIMEOUT_S
    remaining = ask._journal_timeout(time.monotonic() + 0.05)
    assert remaining is not None and 0 < remaining <= 0.05
    assert ask._journal_timeout(time.monotonic() - 1) == 0.0


def test_review_r5_contended_locks_share_single_ask_deadline(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Iterator
    from contextlib import contextmanager

    import hdlib.progress as progress_module

    setup_agent(paths, fake)
    progress_module._write_selector_cache(
        paths.run_root, "HERDR_WORKSPACE_ID", "w1", "sheprd:Local:llstack"
    )
    original_locked = locks._locked
    lock_timeouts: list[float] = []

    @contextmanager
    def contend(lock_path: Path, *args: Any, **kwargs: Any) -> Iterator[Path]:
        if "timeout_s" in kwargs:
            lock_timeouts.append(float(kwargs["timeout_s"]))
        elif len(args) > 1:
            lock_timeouts.append(float(args[1]))
        ready = threading.Event()

        def hold() -> None:
            with original_locked(lock_path, "progress lock busy", 5.0):
                ready.set()
                time.sleep(0.06)

        holder = threading.Thread(target=hold, daemon=True)
        holder.start()
        ready.wait(timeout=2)
        try:
            with original_locked(lock_path, *args, **kwargs) as locked:
                yield locked
        finally:
            holder.join(timeout=2)

    monkeypatch.setattr(progress_module, "_locked", contend)
    turn = TurnResult(
        turn_id=1,
        generation=1,
        status="cancelled",
        text="",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=None,
    )

    def slow_run(
        args: list[str],
        env_var: str,
        value: str,
        timeout_s: float | None = None,
        base: Any = None,
    ) -> tuple[int, str, str]:
        if timeout_s is not None:
            time.sleep(timeout_s)
        return 0, "", ""

    monkeypatch.setattr(progress_module, "_run_sheprd", slow_run)
    monkeypatch.setattr(locks, "POLL_INTERVAL_S", 0.01)
    started = time.monotonic()
    result = ask.settle_ask("w1", 800, transport=client_of(fake), turn=turn)
    elapsed = time.monotonic() - started
    assert result == ask.Settlement("STATUS: cancelled", True)
    assert elapsed < 1.5
    assert len(lock_timeouts) >= 2
    assert all(t <= 0.8 for t in lock_timeouts)
    assert lock_timeouts[-1] < lock_timeouts[0] - 0.05


def _usage_entry(
    entry_id: str,
    ts: str,
    *,
    inp: int,
    out: int = 0,
    cache_read: int = 0,
    cache_write: int = 0,
    cost: float | None = None,
    text: str = "x",
    tool: bool = False,
) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if tool:
        content.append({"type": "toolCall", "id": "call-1", "name": "read", "arguments": {}})
    usage: dict[str, Any] = {
        "input": inp,
        "output": out,
        "cacheRead": cache_read,
        "cacheWrite": cache_write,
    }
    if cost is not None:
        usage["cost"] = {"total": cost}
    return {
        "id": entry_id,
        "type": "message",
        "timestamp": ts,
        "message": {
            "role": "assistant",
            "model": "prov/m1",
            "content": content,
            "usage": usage,
            "stopReason": "stop",
        },
    }


def test_turn_counters_accumulate_once_per_turn(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("done\nSTATUS: done"))
    turn = TurnResult(
        turn_id=5,
        generation=1,
        status="done",
        text="done\nSTATUS: done",
        error=None,
        ctx="",
        blocked_ui=None,
        session_file=str(session),
        compaction_starts=2,
        compaction_ends=3,
        compaction_errors=1,
        auto_retries=4,
    )
    first = ask.settle_ask(
        "w1", 600000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
    )
    assert first.settled
    second = ask.settle_ask(
        "w1", 600000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
    )
    assert second.settled
    events = [e for e in journal_events(paths) if e["event"] == "ask"]
    assert len(events) == 2
    for event in events:
        assert event["compaction_starts"] == 2
        assert event["compaction_ends"] == 3
        assert event["compaction_errors"] == 1
        assert event["auto_retries"] == 4


def test_fallback_pre_advances_on_wait_and_archives_attempt_usage(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths.config.write_text(
        json.dumps(
            {
                "default": {"harness": "pi", "model": "prov/m1"},
                "slots": {
                    "worker": {
                        "harness": "pi",
                        "model": "prov/m1",
                        "fallback": [{"harness": "pi", "model": "prov/m2"}],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    bin_dir = paths.tmp / "bin"
    bin_dir.mkdir()
    pi = bin_dir / "pi"
    catalog = "provider model\nprov m1\nprov m2\n"
    pi.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({catalog!r})\n",
        encoding="utf-8",
    )
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    session = setup_agent(paths, fake)
    header = {"type": "session", "id": "sess-1", "timestamp": "2025-01-01T23:40:00Z"}
    pre_mark = _usage_entry("e0", "2025-01-01T23:50:00Z", inp=500, cost=0.10)
    post1 = _usage_entry(
        "e1",
        "2025-01-01T23:55:00Z",
        inp=100,
        out=50,
        cache_read=20,
        cache_write=10,
        cost=0.02,
        tool=True,
    )
    post2 = _usage_entry("e2", "2025-01-02T00:05:00Z", inp=40, out=30, cost=0.01)
    write_session(session, header, pre_mark, post1, post2)
    state.write_mark("w1", str(session), 2)
    state.touch_retried("w1")
    state.touch_ask_retried("w1")
    state.write_raw("w1", "fallback", '[{"harness":"pi","model":"prov/m2","thinking":""}]\n')
    out = paths.run_dir / "w1-01.md"
    out.write_text("partial\n", encoding="utf-8")
    (paths.run_dir / "w1-01.brief").write_text("Do the work.\n", encoding="utf-8")
    state.write_out("w1", str(out))
    state.write_ask_start("w1", 1700000000)
    state.write_submit_ts("w1", 1700000000)
    state.write_turn_start("w1", 1700000000)
    state.write_pending(
        "w1",
        "fallback",
        "Please continue the brief.",
        {
            "phase": "pre",
            "error": "Bearer tok123 boom",
            "archived": [],
            "failed_at": 1700000000,
            "old_turn_id": 1,
        },
    )

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        assert "Please continue" in message
        fresh = session.with_name("fresh.jsonl")
        write_session(
            fresh,
            _usage_entry(
                "f1",
                "2025-01-02T00:10:00Z",
                inp=10,
                out=5,
                cost=0.005,
                text="fallback done\nSTATUS: done",
            ),
        )
        fake.workers["w1"].session_file = str(fresh)
        return completed()

    fake.prompt_handler = respond
    waited = wait.cmd_wait(["w1"], client_of(fake))
    assert "fallback done" in waited
    assert state.read_model("w1") == "prov/m2"
    assert len(fake.prompts) == 1
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert len(event["attempts"]) == 2
    first_attempt = event["attempts"][0]
    assert first_attempt["model"] == "prov/m1"
    assert first_attempt["session_id"] == "sess-1"
    assert first_attempt["tool_calls"] == 1
    entries = first_attempt["usage_entries"]
    assert [entry["entry_id"] for entry in entries] == ["e1", "e2"]
    assert entries[0]["ts"] != entries[1]["ts"]
    assert entries[0]["input"] == 100
    assert entries[0]["cache_read"] == 20
    assert first_attempt["tokens"] == 250
    assert abs(first_attempt["cost_usd"] - 0.03) < 1e-9
    assert event["attempts"][1]["model"] == "prov/m2"
    assert event["tokens"] == 265
    assert abs(event["cost_usd"] - 0.035) < 1e-9
    assert event["retried"] is True
    assert event["ask_retried"] is True
    assert "tok123" not in json.dumps(event["fallback_errors"])
    assert "[REDACTED]" in json.dumps(event["fallback_errors"])


def test_gate_timings_autofix_history_and_red_skip_reason(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    clock = Clock(1000)
    monkeypatch.setattr(ask, "time", clock)
    outside = paths.repo / "outside.txt"

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        if index == 1:
            outside.write_text("x\n", encoding="utf-8")
        elif index == 2:
            outside.unlink(missing_ok=True)
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    original_run_check = verify.run_check
    check_calls: list[int] = []

    def fake_check(*args: Any, **kwargs: Any) -> tuple[int, str]:
        clock.now += 3
        check_calls.append(1)
        rc = 1 if len(check_calls) < 3 else 0
        name = kwargs.get("name") or "w1"
        (paths.run_dir / f"{name}.check-exit").write_text(f"{rc}\n", encoding="utf-8")
        (paths.run_dir / f"{name}.check-out").write_text("out\n", encoding="utf-8")
        return rc, "out"

    monkeypatch.setattr(verify, "run_check", fake_check)
    _ = original_run_check
    original_scope = verify.run_scope

    def fake_scope(*args: Any, **kwargs: Any) -> Any:
        clock.now += 1
        return original_scope(*args, **kwargs)

    monkeypatch.setattr(verify, "run_scope", fake_scope)
    output = make_ask_call(
        paths,
        fake,
        "w1",
        "Do work.\nScope: `src/a.txt`\nCheck: `check-cmd`\nRed: skip (docs only)\n",
    )
    assert "STATUS: done" in output
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["gate_timings"] == {
        "check_s": 3,
        "scope_s": 1,
        "claims_s": None,
        "red_s": None,
    }
    assert event["autofix_history"] == [
        {"round": 1, "causes": ["check", "scope"]},
        {"round": 2, "causes": ["check"]},
    ]
    assert event["red_skip_reason"] == "docs only"
    assert event["final_outcome"] == "ok"


def test_check_timeout_persists_timed_out_and_wait_timeout(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    first = make_ask_call(paths, fake, "w1", "Do it.\nCheck: `sleep 2`", "--timeout", "300")
    assert "STATUS: still_working" in first
    assert state.check_timed_out("w1")
    assert state.read_gate_timings("w1")["check_s"] is not None
    original_run_check = verify.run_check

    def ok_check(*args: Any, **kwargs: Any) -> tuple[int, str]:
        return original_run_check("true", *args[1:], **kwargs)

    monkeypatch.setattr(verify, "run_check", ok_check)
    waited = wait.cmd_wait(["w1"], client_of(fake))
    assert "STATUS: done" in waited
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["check_timed_out"] is True
    assert event["wait_timeouts"] == 1
    assert event["final_outcome"] == "ok"


def test_wait_timeout_bound_to_ask_id_and_any_loser_not_counted(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    state.write_ask_id("w1", "a" * 32)
    ask.record_wait_timeout("w1", "b" * 32)
    assert state.read_wait_timeouts("w1") == 0
    ask.record_wait_timeout("w1", "a" * 32)
    assert state.read_wait_timeouts("w1") == 1
    _wait_setup(paths, fake, "a", delay=0.0)
    _wait_setup(paths, fake, "b", delay=10.0)
    output = wait.cmd_wait(["--any", "a", "b", "--timeout", "5000"], client_of(fake))
    assert "--- still_working: b" in output
    assert state.read_wait_timeouts("b") == 0


def test_new_ask_rotates_ask_id_and_resets_telemetry(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    state.write_ask_id("w1", "c" * 32)
    state.add_counter("w1", "wait-timeouts", 3)
    state.set_gate_timing("w1", "check_s", 9)
    state.write_check_timed_out("w1")
    state.touch_ask_retried("w1")
    state.append_autofix_history("w1", 1, ["check"])
    output = make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert output == "asked w1"
    ask_id = state.read_ask_id("w1")
    assert ask_id != "c" * 32
    assert len(ask_id) == 32
    assert state.read_wait_timeouts("w1") == 0
    assert state.read_gate_timings("w1") == {
        "check_s": None,
        "scope_s": None,
        "claims_s": None,
        "red_s": None,
    }
    assert not state.check_timed_out("w1")
    assert not state.ask_retried("w1")
    assert state.read_autofix_history("w1") == []
    assert state.read_attempts("w1") == []


def test_done_with_failing_check_after_autofix_journals_fail(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond

    def failing_check(*args: Any, **kwargs: Any) -> tuple[int, str]:
        name = kwargs.get("name") or "w1"
        (paths.run_dir / f"{name}.check-exit").write_text("1\n", encoding="utf-8")
        (paths.run_dir / f"{name}.check-out").write_text("bad\n", encoding="utf-8")
        return 1, "bad"

    monkeypatch.setattr(verify, "run_check", failing_check)
    output = make_ask_call(paths, fake, "w1", "Do it.\nCheck: `check-cmd`")
    assert "STATUS: done" in output
    assert "--- autofix 2/2" in output
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["status"] == "STATUS: done"
    assert event["check_exit"] == "1"
    assert event["final_outcome"] == "fail"


def test_exhausted_provider_error_journals_redacted_rpc_error(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("working\nSTATUS: done"))
    state.touch_retried("w1")
    turn = TurnResult(
        turn_id=9,
        generation=1,
        status="provider_error",
        text="",
        error="Bearer secret99",
        ctx="",
        blocked_ui=None,
        session_file=str(session),
    )
    result = ask.settle_ask(
        "w1", 600000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
    )
    assert result.output.startswith("STATUS: provider_error")
    events = [e for e in journal_events(paths) if e["event"] == "ask"]
    assert len(events) == 1
    event = events[-1]
    assert event["status"] == "STATUS: provider_error"
    assert event["final_outcome"] == "provider_error"
    assert event["provider_errors"] == ["Bearer [REDACTED]"]
    assert "secret99" not in json.dumps(event)
    state.write_ask_end("w1", int(time.time()))
    waited = finish_agent(paths, fake)
    assert waited.startswith("STATUS: provider_error")
    assert "STATUS: done" not in waited
    assert "working" not in waited
    assert "secret99" not in waited
    assert state.read_reply_text("w1") == "STATUS: provider_error"


@pytest.mark.parametrize("failing", [True, False])
def test_finish_reviewer_marks_done_only_for_settled_success(
    paths: Paths, fake: FakeHerdr, failing: bool
) -> None:
    session = setup_agent(paths, fake, "w1", role="reviewer")
    write_session(session, pi_reply("findings\nSTATUS: done"))
    if failing:
        state.touch_retried("w1")
    state.write_review_id("w1", "r1")
    out = paths.run_dir / "w1-01.md"
    out.write_text("findings\n", encoding="utf-8")
    state.write_out("w1", str(out))
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    state.write_turn_start("w1", 100)
    turn = TurnResult(
        turn_id=9,
        generation=1,
        status="provider_error" if failing else "done",
        text="" if failing else "findings\nSTATUS: done",
        error="Bearer secret99" if failing else None,
        ctx="",
        blocked_ui=None,
        session_file=str(session),
    )
    result = ask.finish("w1", 600000, transport=client_of(fake), turn=turn)
    marker = paths.run_root / "review-done" / "r1"
    if failing:
        assert result.startswith("STATUS: provider_error")
        assert not marker.exists()
        waited = finish_agent(paths, fake)
        assert waited.startswith("STATUS: provider_error")
        assert not marker.exists()
    else:
        assert "STATUS: done" in result
        assert marker.exists()


def test_cancelled_settlement_journals_cancelled_outcome(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake)
    err = pi_error("429 rate limited")
    err["timestamp"] = iso_ts(104)
    write_session(session, pi_reply("working\nSTATUS: done"), err)
    state.write_ask_start("w1", 100)
    state.write_submit_ts("w1", 100)
    turn = TurnResult(
        turn_id=3,
        generation=1,
        status="cancelled",
        text="",
        error="aborted",
        ctx="",
        blocked_ui=None,
        session_file=str(session),
        ended_ts=105,
    )
    result = ask.settle_ask(
        "w1", 600000, transport=client_of(fake), deadline=time.monotonic() + 5, turn=turn
    )
    assert result.output.startswith("STATUS: cancelled")
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["final_outcome"] == "cancelled"
    state.write_ask_end("w1", int(time.time()))
    waited = finish_agent(paths, fake)
    assert waited.startswith("STATUS: cancelled")
    assert "STATUS: provider_error" not in waited
    assert "STATUS: done" not in waited
    assert "429" not in waited
    assert state.read_reply_text("w1") == "STATUS: cancelled"


def test_stop_journals_stopped_and_note_carries_ask_id(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake)

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        write_session(session, pi_reply("done\nSTATUS: done"))
        return completed()

    fake.prompt_handler = respond
    assert make_ask_call(paths, fake, "w1", "Q", "--no-wait") == "asked w1"
    expected_ask_id = state.read_ask_id("w1")
    assert len(expected_ask_id) == 32
    stopped = spawn.cmd_stop("w1", transport=client_of(fake))
    assert stopped.startswith("stopped w1")
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["final_outcome"] == "stopped"
    assert event["ask_id"] == expected_ask_id
    note = journal.journal_note("w1", "root cause", run_dir=paths.run_dir, run_root=paths.run_root)
    assert note["ask_id"] == expected_ask_id


def test_rv_w1a_slow_fallback_spawn_keeps_prompt_pending_after_deadline(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    slot = {
        "harness": "pi",
        "model": "prov/m1",
        "fallback": [{"harness": "pi", "model": "prov/m2"}],
    }
    paths.config.write_text(
        json.dumps({"default": {"harness": "pi", "model": "prov/m1"}, "slots": {"worker": slot}}),
        encoding="utf-8",
    )
    setup_agent(paths, fake)
    state.write_raw("w1", "fallback", json.dumps(slot["fallback"]))
    state.write_pending(
        "w1", "fallback", "Continue", {"phase": "pre", "error": "oops", "old_turn_id": 1}
    )
    state.write_ask_start("w1", 100)
    original_spawn = fake.spawn

    def slow_spawn(launch: Any) -> Any:
        result = original_spawn(launch)
        time.sleep(0.4)
        return result

    def no_validate(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(fake, "spawn", slow_spawn)
    monkeypatch.setattr(spawn, "validate_slot_models", no_validate)
    output = wait.cmd_wait(["w1", "--timeout", "250"], client_of(fake))
    assert output.startswith("STATUS: still_working")
    assert fake.prompts == []
    pending = state.read_pending("w1")
    assert pending is not None and pending["kind"] == "fallback"
    assert pending["data"]["phase"] == "prompt"


def test_rv_w1a_wait_timeout_under_held_settle_lock_returns_promptly(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    fake.pending.clear()
    entered = threading.Event()

    def hold() -> None:
        with locks.settle_lock(paths.run_dir, "w1"):
            entered.set()
            time.sleep(0.35)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert entered.wait(1)
        started = time.monotonic()
        output = wait.cmd_wait(["w1", "--timeout", "20"], client_of(fake))
        elapsed = time.monotonic() - started
    finally:
        holder.join(timeout=5)
    assert output.startswith("STATUS: still_working")
    assert elapsed < 0.2


def test_rv_w1a_usage_splits_only_on_lf_and_counts_missing_usage(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)
    pre = pi_reply("earlier", 500)
    post = pi_reply("new", 100)
    error = pi_error("error")
    pre["id"] = "pre"
    post["id"] = "post"
    error["id"] = "error"
    error["timestamp"] = "2025-01-02T00:01:00Z"
    session.write_text(
        "".join(
            json.dumps(item, ensure_ascii=False) + "\n"
            for item in [
                {"type": "session", "id": "s"},
                {"type": "message", "message": {"role": "user", "content": "a\u2028b"}},
                pre,
                post,
                error,
            ]
        ),
        encoding="utf-8",
    )
    result = state.ask_session_usage(str(session), 3)
    assert result["tokens"] == 100
    assert [entry["entry_id"] for entry in result["usage_entries"]] == ["post", "error"]
    assert result["turns"] == 2
    missing = result["usage_entries"][1]
    assert missing["input"] == 0
    assert missing["output"] == 0
    assert missing["cache_read"] == 0
    assert missing["cache_write"] == 0
    assert missing["cost_usd"] is None


def test_rv_w1a_legacy_single_line_mark_excludes_pre_mark_tokens(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("old", 500), pi_reply("new", 100))
    state.write("w1", "mark", f"{session} 1")
    assert reply_module.read_mark_file(state.path("w1", "mark")) == (str(session), 1)
    result = state.archive_ask_attempt("w1", client_of(fake))
    assert result is not None
    assert result["tokens"] == 100


def test_rv_w1a_late_ask_id_read_does_not_count_new_ask_timeout(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake)

    def race(*args: Any) -> None:
        old = state.read_ask_id("w1")
        spawn.cmd_stop("w1", transport=client_of(fake))
        setup_agent(paths, fake)
        make_ask_call(paths, fake, "w1", "Q", "--no-wait")
        assert state.read_ask_id("w1") != old
        return None

    monkeypatch.setattr(ask, "_wait_turn", race)
    output = make_ask_call(paths, fake, "w1", "Q")
    assert output.startswith("STATUS: still_working")
    assert state.read_wait_timeouts("w1") == 0


def test_rv_w1a_telemetry_rotation_is_atomic_against_old_waiter(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake)
    make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    old = state.read_ask_id("w1")
    spawn.cmd_stop("w1", transport=client_of(fake))
    setup_agent(paths, fake)
    original_write_id = state.write_ask_id

    def interleave(name: str, value: str) -> None:
        ask.record_wait_timeout(name, old)
        original_write_id(name, value)

    monkeypatch.setattr(state, "write_ask_id", interleave)
    make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert state.read_ask_id("w1") != old
    assert state.read_wait_timeouts("w1") == 0


def test_rv_w1a_ready_old_turn_does_not_count_new_ask_timeout(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake)
    make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    old = state.read_ask_id("w1")

    def race(*args: Any, **kwargs: Any) -> tuple[dict[str, TurnResult], dict[str, HdError]]:
        turn_id = state.read_turn_id("w1")
        assert turn_id is not None
        turn = fake.pending[("w1", turn_id)]
        spawn.cmd_stop("w1", transport=client_of(fake))
        setup_agent(paths, fake)
        make_ask_call(paths, fake, "w1", "Q", "--no-wait")
        assert state.read_ask_id("w1") != old
        time.sleep(0.04)
        return {"w1": turn}, {}

    monkeypatch.setattr(wait, "_poll", race)
    output = wait.cmd_wait(["w1", "--timeout", "30"], client_of(fake))
    assert output.startswith("STATUS: still_working")
    assert state.read_wait_timeouts("w1") == 0


def test_rv_w1a_nonconsecutive_stale_turn_is_not_double_counted(
    paths: Paths, fake: FakeHerdr
) -> None:
    session = setup_agent(paths, fake)

    def handler(name: str, message: str, index: int) -> TurnResult:
        if index == 1:
            return TurnResult(
                1, 1, "provider_error", "", "err", "", None, str(session), auto_retries=2
            )
        return TurnResult(
            2, 1, "done", "STATUS: done", None, "", None, str(session), auto_retries=1
        )

    fake.prompt_handler = handler
    make_ask_call(paths, fake, "w1", "Q\nCheck: `sleep 1`", "--no-wait")
    old_turn = fake.pending[("w1", 1)]
    first = ask.finish("w1", 200, transport=client_of(fake), turn=old_turn)
    assert first.startswith("STATUS: still_working")
    assert state.read("w1", "auto-retries") == "3"
    second = ask.finish(
        "w1", 200, transport=client_of(fake), turn=old_turn, deadline=time.monotonic() - 1
    )
    assert second.startswith("STATUS: still_working")
    assert state.read("w1", "auto-retries") == "3"


def test_rv_w1a_stop_preserves_ready_turn_rpc_counters(paths: Paths, fake: FakeHerdr) -> None:
    session = setup_agent(paths, fake)

    def handler(name: str, message: str, index: int) -> TurnResult:
        return TurnResult(
            1,
            1,
            "done",
            "STATUS: done",
            None,
            "",
            None,
            str(session),
            auto_retries=3,
            compaction_starts=2,
        )

    fake.prompt_handler = handler
    make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    state.write_session("w1", str(session))
    turn_id = state.read_turn_id("w1")
    assert turn_id is not None
    pi_rpc._persist_turn_result(paths.run_dir, "w1", fake.pending[("w1", turn_id)])
    rpc = pi_rpc.RpcTransport()
    ready = rpc.wait_handle(paths.run_dir, "w1", turn_id).wait(timeout_s=0.0)
    assert ready is not None
    assert ready.auto_retries == 3
    assert ready.compaction_starts == 2
    spawn.cmd_stop("w1", transport=rpc)
    event = journal_events(paths)[-1]
    assert event["event"] == "ask"
    assert event["auto_retries"] == 3
    assert event["compaction_starts"] == 2


def test_rv_w1a_check_s_accumulates_across_timeout_retry(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    first = make_ask_call(
        paths,
        fake,
        "w1",
        "Q\nCheck: `if ! test -e flag-rv; then touch flag-rv; sleep 3; fi`",
        "--timeout",
        "2200",
    )
    assert first.startswith("STATUS: still_working")
    assert state.read_gate_timings("w1")["check_s"] is not None
    assert (state.read_gate_timings("w1")["check_s"] or 0) >= 2
    waited = wait.cmd_wait(["w1"], client_of(fake))
    assert "STATUS: done" in waited
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["gate_timings"]["check_s"] >= 2
    assert event["check_timed_out"] is True


def test_rv_w1a_scope_s_none_when_readonly_scope_skipped(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    state.write_base("w1", "tree")
    state.write_head("w1", "old")
    state.write_role("w1", "scout")
    turn = TurnResult(1, 1, "done", "STATUS: done", None, "", None, str(session))
    scope_calls: list[Any] = []

    def fake_scope(*args: Any, **kwargs: Any) -> list[str]:
        scope_calls.append(args)
        return []

    def fake_git(*args: Any) -> tuple[int, str]:
        return 0, "new"

    monkeypatch.setattr(ask, "_git_stdout", fake_git)
    monkeypatch.setattr(ask, "_tree_clean", lambda cwd: True)
    monkeypatch.setattr(verify, "run_scope", fake_scope)
    result = ask.settle_ask("w1", 5000, transport=client_of(fake), turn=turn)
    assert scope_calls == []
    assert "skipping read-only scope check" in result.output
    event = journal_events(paths)[-1]
    assert event["gate_timings"]["scope_s"] is None


def test_rv_w1a_scope_s_recorded_on_critic_provider_error_diff(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    state.write_base("w1", "tree")
    state.write_head("w1", "head")
    state.write_role("w1", "ui-critic")
    state.touch_retried("w1")
    turn = TurnResult(1, 1, "provider_error", "", "err", "", None, str(session))
    diff_calls: list[Any] = []

    def fake_diff(*args: Any, **kwargs: Any) -> list[str]:
        diff_calls.append(args)
        return ["file"]

    def fake_git(*args: Any) -> tuple[int, str]:
        return 0, "head"

    monkeypatch.setattr(ask, "_git_stdout", fake_git)
    monkeypatch.setattr(verify, "diff_changed_strict", fake_diff)
    monkeypatch.setattr(verify, "git_state_fingerprint_strict", lambda *a, **k: "head")
    monkeypatch.setattr(state, "read_critic_state", lambda name: "head")
    result = ask.settle_ask("w1", 5000, transport=client_of(fake), turn=turn)
    assert len(diff_calls) == 1
    assert "--- scope: 1 changed, 1 outside Scope" in result.output
    event = journal_events(paths)[-1]
    assert event["gate_timings"]["scope_s"] is not None


def test_rv_w1a_scheduled_retry_not_counted_until_dispatched(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)

    def handler(name: str, message: str, index: int) -> TurnResult:
        return TurnResult(1, 1, "provider_error", "", "err", "", None, str(session))

    fake.prompt_handler = handler
    original_write_pending = state.write_pending

    def expire_after_write(*args: Any, **kwargs: Any) -> None:
        original_write_pending(*args, **kwargs)
        time.sleep(0.35)

    monkeypatch.setattr(state, "write_pending", expire_after_write)
    output = make_ask_call(paths, fake, "w1", "Q", "--timeout", "250")
    assert output.startswith("STATUS: still_working")
    spawn.cmd_stop("w1", transport=client_of(fake))
    event = journal_events(paths)[-1]
    assert len(fake.prompts) == 1
    assert event["ask_retried"] is False


def test_rv_w1a_manual_exit_124_is_not_check_timeout(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    output = make_ask_call(paths, fake, "w1", "Q\nCheck: `exit 124`", "--timeout", "6000")
    assert "exit=124" in output
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["check_timed_out"] is False


def test_rv_w1a_02_early_wait_binds_to_first_ask_id(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    assert state.read_ask_id("w1") == ""

    def publish() -> None:
        time.sleep(0.06)
        make_ask_call(paths, fake, "w1", "Q", "--no-wait")

    publisher = threading.Thread(target=publish)
    publisher.start()
    try:
        output = wait.cmd_wait(["w1", "--timeout", "2000"], client_of(fake))
    finally:
        publisher.join(timeout=5)
    assert "STATUS: done" in output
    assert state.exists("w1", "ask-end")


def test_rv_w1a_02_concurrent_wait_timeout_under_settle_lock_counts_both(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)

    def handler(*args: Any) -> TurnResult:
        if len(fake.prompts) == 1:
            return TurnResult(1, 1, "provider_error", "", "err", "", None, str(session))
        return TurnResult(2, 1, "done", "STATUS: done", None, "", None, str(session))

    fake.prompt_handler = handler
    make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    turn = fake.pending[("w1", 1)]
    started = threading.Event()
    original_wait_handle = fake.wait_handle

    def get_handle(directory: Path, name: str, turn_id: int) -> Any:
        handle = original_wait_handle(directory, name, turn_id)
        if threading.current_thread() is not threading.main_thread() and turn_id == 2:
            fake.ready_at[("w1", 2)] = time.monotonic() + 10
            started.set()
        return handle

    monkeypatch.setattr(fake, "wait_handle", get_handle)
    first_output: list[str] = []

    def settle() -> None:
        first_output.append(ask.finish("w1", 400, transport=client_of(fake), turn=turn))

    settler = threading.Thread(target=settle)
    settler.start()
    try:
        assert started.wait(2)
        started_at = time.monotonic()
        second = wait.cmd_wait(["w1", "--timeout", "50"], client_of(fake))
        second_elapsed = time.monotonic() - started_at
    finally:
        settler.join(timeout=5)
    assert second.startswith("STATUS: still_working")
    assert second_elapsed < 0.2
    assert first_output and first_output[0].startswith("STATUS: still_working")
    fake.ready_at[("w1", 2)] = 0
    last = wait.cmd_wait(["w1", "--timeout", "1000"], client_of(fake))
    assert "STATUS: done" in last
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["wait_timeouts"] == 2


def test_rv_w1a_02_check_s_not_carried_across_autofix_after_timeout(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    cmd = (
        "if ! test -e flag; then touch flag; sleep 2; "
        "elif ! test -e flag2; then touch flag2; sleep 1.1; exit 1; fi"
    )
    first = make_ask_call(paths, fake, "w1", f"Q\nCheck: `{cmd}`", "--timeout", "1200")
    assert first.startswith("STATUS: still_working")
    waited = wait.cmd_wait(["w1", "--timeout", "5000"], client_of(fake))
    assert "STATUS: done" in waited
    event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
    assert event["check_timed_out"] is True
    assert event["autofix"] == 1
    assert event["gate_timings"]["check_s"] == 0


def test_rv_w1a_02_manual_exit_124_under_tiny_budget_is_not_timeout(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_agent(paths, fake)
    rc, _ = verify.run_check("sleep 2", cwd=paths.repo, timeout_s=0.05)
    assert rc == 124
    assert verify.last_check_timed_out() is True
    rc, _ = verify.run_check("exit 124", cwd=paths.repo, timeout_s=0.05)
    assert rc == 124
    assert verify.last_check_timed_out() is False
    event: dict[str, Any] = {}
    for _ in range(3):
        make_ask_call(paths, fake, "w1", "Q\nCheck: `exit 124`", "--no-wait")
        wait.cmd_wait(["w1", "--timeout", "50"], client_of(fake))
        if not state.exists("w1", "ask-end"):
            wait.cmd_wait(["w1", "--timeout", "2000"], client_of(fake))
        event = [e for e in journal_events(paths) if e["event"] == "ask"][-1]
        if event["check_timed_out"] is False:
            break
    assert event["check_timed_out"] is False
