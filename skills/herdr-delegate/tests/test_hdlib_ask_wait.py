from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import hdlib.ask as ask
import hdlib.brief as briefs
import hdlib.cli as cli
import hdlib.env as hd_env
import hdlib.gates as gates
import hdlib.herdr as herdr
import hdlib.locks as locks
import hdlib.spawn as spawn
import hdlib.state as state
import hdlib.verify as verify
import hdlib.wait as wait
import pytest
from conftest import pid_alive
from hdlib.errors import HdError
from hdlib.herdr import AgentWaitHandle, HerdrClient
from hdlib.zcode_iface import NullZCodeAdapter, ZCodeAdapter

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
    monkeypatch.setenv("HERDR_ENV", "1")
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
        self.terminated = False
        self.killed = False

    def poll(self) -> int | None:
        return self._poll

    def wait(self, timeout: float | None = None) -> int:
        self._poll = self.code
        return self.code

    def terminate(self) -> None:
        self.terminated = True
        self._poll = self.code

    def kill(self) -> None:
        self.killed = True
        self._poll = self.code

    def cancel(self, grace_s: float = 5.0) -> None:
        self._poll = self.code


class FakeHerdr:
    def __init__(self, checkout: Path, session_dir: Path) -> None:
        self.checkout = checkout
        self.session_dir = session_dir
        self.agents: dict[str, Agent] = {}
        self.sessions: dict[str, Path] = {}
        self.prompts: list[tuple[str, str, bool, int | None]] = []
        self.prompt_untils: list[tuple[str, ...] | None] = []
        self.prompt_handler: Callable[[str, str, int], subprocess.CompletedProcess[str]] | None = (
            None
        )
        self.wait_rc = 0
        self.screens: dict[str, str] = {}
        self.pane_close_rc = 0
        self.calls: list[list[str]] = []
        self.tab_seq = 0
        self.pane_seq = 0
        self.panes: dict[str, list[str]] = {}

    def add_agent(self, name: str, *, status: str = "idle", kind: str = "pi") -> Path:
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
        self.calls.append(["agent", "get", target])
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
        self.calls.append(["agent", "prompt", target, message])
        self.prompts.append((target, message, wait, timeout_ms))
        self.prompt_untils.append(tuple(until) if until is not None else None)
        name = target.rsplit("-", 1)[0]
        if self.prompt_handler is not None:
            return self.prompt_handler(name, message, len(self.prompts))
        return completed()

    def agent_start(
        self,
        target: str,
        *,
        kind: str,
        pane: str,
        command: Sequence[str],
        timeout_ms: int = 60000,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["agent", "start", target, "--kind", kind, "--pane", pane])
        name = target.rsplit("-", 1)[0]
        session = self.sessions.get(name)
        if session is None:
            session = self.session_dir / f"{target}.jsonl"
            session.write_text("", encoding="utf-8")
            self.sessions[name] = session
        self.agents[target] = Agent(status="idle", pane=pane, session=session)
        return completed("{}")

    def agent_read(
        self,
        target: str,
        *,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["agent", "read", target, "--source", source, "--lines", str(lines)])
        return completed(self.screens.get(target, "SCREEN\n"))

    def agent_wait_handle(self, target: str, *, timeout_ms: int | None = None) -> AgentWaitHandle:
        self.calls.append(["agent", "wait", target])
        return cast(AgentWaitHandle, FakeHandle(self.wait_rc))

    def pane_read(
        self, pane: str, *, source: str = "visible", timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "read", pane, "--source", source])
        return completed(self.screens.get(pane, "SCREEN\n"))

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "close", pane])
        if self.pane_close_rc:
            return completed(returncode=self.pane_close_rc, stderr="pane close failed")
        return completed()

    def tab_create(
        self,
        workspace: str,
        *,
        cwd: str,
        label: str,
        env: Mapping[str, str] | None = None,
        no_focus: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["tab", "create", workspace, cwd, label])
        self.tab_seq += 1
        self.pane_seq += 1
        pane = f"p{self.pane_seq}"
        tab = f"{workspace}:t{self.tab_seq}"
        self.panes[tab] = [pane]
        payload = {"tab": {"tab_id": tab}, "root_pane": {"pane_id": pane}}
        return completed(json.dumps({"result": payload}))

    def pane_list(
        self, workspace: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "list", workspace])
        panes = [
            {"pane_id": pane, "tab_id": tab, "scroll": {"viewport_rows": 52}}
            for tab, values in self.panes.items()
            for pane in values
        ]
        return completed(json.dumps({"result": {"panes": panes}}))

    def pane_split(
        self,
        anchor: str,
        *,
        direction: str,
        cwd: str,
        env: Mapping[str, str] | None = None,
        no_focus: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "split", anchor, direction, cwd])
        self.pane_seq += 1
        pane = f"p{self.pane_seq}"
        for values in self.panes.values():
            if anchor in values:
                values.append(pane)
                return completed(json.dumps({"result": {"pane": {"pane_id": pane}}}))
        return completed(returncode=1, stderr=f"pane {anchor} not found")

    def workspace_list(self, *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        entry = {"workspace_id": "w1", "worktree": {"checkout_path": str(self.checkout)}}
        return completed(json.dumps({"result": {"workspaces": [entry]}}))


@pytest.fixture
def fake(paths: Paths) -> FakeHerdr:
    return FakeHerdr(paths.repo, paths.sessions)


def client_of(fake: FakeHerdr) -> HerdrClient:
    return cast(HerdrClient, fake)


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def time(self) -> float:
        return self.now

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
    return ask.cmd_ask(arguments, client_of(fake), NullZCodeAdapter())


def finish_agent(paths: Paths, fake: FakeHerdr, name: str = "w1") -> str:
    return ask.finish(name, 600000, client=client_of(fake), zcode=NullZCodeAdapter())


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
    target, message, wait_flag, timeout_ms = fake.prompts[0]
    assert target == hd_env.target("w1")
    assert wait_flag is True
    assert timeout_ms == 5000
    assert fake.prompt_untils[0] == ("working", "blocked")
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
    _target, _message, wait_flag, timeout_ms = fake.prompts[0]
    assert wait_flag is True
    assert timeout_ms == 12345
    assert fake.prompt_untils[0] is None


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
    assert all(reason != "Fix the brief per skills/brief/SKILL.md." for reason in event["reasons"])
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
    root = str(herdr.tree_root(paths.repo))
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
        alive=lambda target: True,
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

    fake.agents[hd_env.target("rv")].status = "idle"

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
        alive=lambda target: True,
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
    fake.prompt_handler = lambda target, message, index: completed("timeout waiting", returncode=1)
    output = make_ask_call(paths, fake, "w1", "Q", "--timeout", "5")
    assert "STATUS: still_working" in output
    assert "w1 has not finished; continue with: hd wait w1" in output
    assert state.exists("w1", "ask-start")
    assert not state.exists("w1", "ask-end")
    assert fake.prompts[0][3] == 5


def test_cmd_ask_dispatch_stderr_timeout_leaves_the_ask_open(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    fake.prompt_handler = lambda target, message, index: completed(
        stderr="timeout waiting", returncode=1
    )
    output = make_ask_call(paths, fake, "w1", "Q")
    assert "STATUS: still_working" in output
    assert state.exists("w1", "ask-start")
    assert not state.exists("w1", "ask-end")


def test_cmd_ask_no_wait_startup_timeout_keeps_the_ask_open(paths: Paths, fake: FakeHerdr) -> None:
    setup_agent(paths, fake)
    fake.prompt_handler = lambda target, message, index: completed("timeout waiting", returncode=1)
    with pytest.raises(HdError, match="timeout waiting"):
        make_ask_call(paths, fake, "w1", "Q", "--no-wait")
    assert not state.exists("w1", "ask-end")
    assert state.exists("w1", "ask-start")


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


class DispatchZCode:
    def __init__(self, verdict: str = "", error: str = "") -> None:
        self.verdict = verdict
        self.error = error
        self.dispatches: list[tuple[str, str, int, str, bool]] = []
        self.waits: list[tuple[str, int]] = []

    def in_flight(self, name: str) -> bool:
        return False

    def dispatch_prompt(
        self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
    ) -> str:
        self.dispatches.append((name, message, timeout_ms, tag, no_wait))
        if self.error:
            raise HdError(self.error)
        return self.verdict

    def wait_turn(self, name: str, timeout_ms: int) -> str:
        self.waits.append((name, timeout_ms))
        return "completed"

    def ctx(self, name: str) -> str:
        return ""


def setup_zcode_agent(paths: Paths, fake: FakeHerdr, name: str = "z1") -> Path:
    session = setup_agent(paths, fake, name)
    state.write_kind(name, "zcode")
    zdir = paths.run_dir / f"{name}.zcode"
    zdir.mkdir(parents=True, exist_ok=True)
    (zdir / "pane").write_text("p1\n", encoding="utf-8")
    fake.agents["p1"] = Agent(status="idle", pane="p1", session=session)
    return session


def test_cmd_ask_zcode_returns_dispatch_verdict_without_a_second_wait(
    paths: Paths, fake: FakeHerdr
) -> None:
    setup_zcode_agent(paths, fake)
    zcode = DispatchZCode(verdict="timeout")
    output = ask.cmd_ask(["z1", "Q", "--timeout", "5"], client_of(fake), cast(ZCodeAdapter, zcode))
    assert len(zcode.dispatches) == 1
    assert zcode.dispatches[0][2] == 5
    assert zcode.waits == []
    assert "STATUS: still_working" in output
    assert state.exists("z1", "ask-start")
    assert not state.exists("z1", "ask-end")


def test_cmd_ask_zcode_dispatch_error_closes_the_ask(paths: Paths, fake: FakeHerdr) -> None:
    setup_zcode_agent(paths, fake)
    zcode = DispatchZCode(error="dispatch denied")
    with pytest.raises(HdError, match="dispatch denied"):
        ask.cmd_ask(["z1", "Q"], client_of(fake), cast(ZCodeAdapter, zcode))
    assert len(zcode.dispatches) == 1
    assert state.exists("z1", "ask-end")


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
            fake.agents[hd_env.target("w1")].session = fresh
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


def _fallback_zcode_state(paths: Paths) -> tuple[Path, Path]:
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    state.write_role("z1", "worker")
    state.write_slot("z1", "worker")
    state.write_kind("z1", "zcode")
    state.write_model("z1", "prov/m1")
    state.write_cwd("z1", str(paths.repo))
    state.write_raw(
        "z1",
        "fallback",
        '[{"harness":"zcode","model":"prov/m2","thinking":""}]\n',
    )
    out = paths.run_dir / "z1-01.md"
    out.write_text("partial\n", encoding="utf-8")
    state.write_out("z1", str(out))
    state.write_mark("z1", "/sessions/z1.jsonl", 0)
    log_dir = paths.run_dir / "z1.zcode" / "log"
    log_dir.mkdir(parents=True)
    (log_dir / "entry.log").write_text("old log\n", encoding="utf-8")
    return out, log_dir


def test_fallback_switch_moves_the_adapter_log_dir_and_rewrites_the_error(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, log_dir = _fallback_zcode_state(paths)
    zcode = FakeZCode()
    zcode.panes["z1"] = "p9"
    zcode.log_dirs["z1"] = str(log_dir)
    spawned: list[tuple[str, str, dict[str, Any]]] = []

    def fake_spawn(name: str, slot: str, **kwargs: Any) -> str:
        spawned.append((name, slot, kwargs))
        return "spawned"

    monkeypatch.setattr(spawn, "cmd_spawn", fake_spawn)
    line = ask._fallback_switch(
        "z1",
        f"provider failed in {log_dir}",
        client=client_of(fake),
        zcode=cast(ZCodeAdapter, zcode),
    )
    moved = paths.run_dir / "z1.zcode-log-1"
    assert not log_dir.exists()
    assert (moved / "entry.log").read_text(encoding="utf-8") == "old log\n"
    assert str(moved) in line
    assert str(log_dir) not in line
    assert state.read_tried("z1") == ["prov/m1"]
    assert state.read_tried_errors("z1") == [f"provider failed in {moved}"]
    assert json.loads(state.read_fallback("z1")) == []
    assert state.read_out("z1") == str(out)
    assert not state.exists("z1", "mark")
    assert spawned[0][0:2] == ("z1", "worker")
    assert spawned[0][2]["keep_ask_state"] is True
    assert spawned[0][2]["model"] == "prov/m2"


def test_fallback_switch_keeps_state_when_pane_close_fails(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    out, log_dir = _fallback_zcode_state(paths)
    fake.pane_close_rc = 1
    zcode = FakeZCode()
    zcode.panes["z1"] = "p9"
    zcode.log_dirs["z1"] = str(log_dir)
    before = {
        "fallback": state.read_fallback("z1"),
        "out": state.read_out("z1"),
        "mark": state.read_mark("z1"),
    }
    spawned: list[str] = []

    def fake_spawn(name: str, slot: str, **kwargs: Any) -> str:
        spawned.append(name)
        return "spawned"

    monkeypatch.setattr(spawn, "cmd_spawn", fake_spawn)
    with pytest.raises(HdError, match="pane close failed"):
        ask._fallback_switch(
            "z1",
            f"provider failed in {log_dir}",
            client=client_of(fake),
            zcode=cast(ZCodeAdapter, zcode),
        )
    assert state.read_tried("z1") == []
    assert state.read_tried_errors("z1") == []
    assert state.read_fallback("z1") == before["fallback"]
    assert state.read_out("z1") == before["out"]
    assert state.read_mark("z1") == before["mark"]
    assert (log_dir / "entry.log").read_text(encoding="utf-8") == "old log\n"
    assert not (paths.run_dir / "z1.zcode-log-1").exists()
    assert spawned == []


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


class FakeZCode:
    def __init__(self) -> None:
        self.settled: dict[str, str] = {}
        self.exits: dict[str, str] = {}
        self.replies: dict[str, str] = {}
        self.panes: dict[str, str] = {}
        self.log_dirs: dict[str, str] = {}

    def settled_state(self, name: str) -> str:
        return self.settled.get(name, "")

    def exit_marker(self, name: str) -> str:
        return self.exits.get(name, "")

    def print_exit(self, name: str) -> str:
        return "STATUS: tui_exited"

    def reply_text(self, name: str) -> str:
        return self.replies.get(name, "")

    def provider_error(self, name: str) -> str:
        return ""

    def ctx(self, name: str) -> str:
        return "7k"

    def pane(self, name: str) -> str:
        return self.panes.get(name, "")

    def log_dir(self, name: str) -> str:
        return self.log_dirs.get(name, "")


class RetryingZCode(FakeZCode):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []

    def provider_error(self, name: str) -> str:
        return "z-overloaded" if self.settled.get(name) == "failed" else ""

    def dispatch_prompt(
        self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
    ) -> str:
        self.tags.append(tag)
        self.settled[name] = "completed"
        self.replies[name] = "STATUS: done"
        return "completed"


def test_settle_ask_preserves_zcode_error_across_retry(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_zcode_agent(paths, fake, "z1")
    state.write_ask_start("z1", 100)
    state.write_submit_ts("z1", 100)
    state.write_turn_start("z1", 100)
    zcode = RetryingZCode()
    zcode.settled["z1"] = "failed"
    adapter = cast(ZCodeAdapter, zcode)
    monkeypatch.setattr(ask, "time", Clock(105))
    output = ask.finish("z1", 600000, client=client_of(fake), zcode=adapter)
    assert "STATUS: done" in output
    assert zcode.tags == ["retry"]
    event = journal_events(paths)[-1]
    assert event["provider_errors"] == ["z-overloaded"]
    assert state.read_archived_provider_errors("z1") == ["z-overloaded"]


def test_settle_ask_retries_an_empty_reply(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = setup_agent(paths, fake)
    write_session(session, pi_reply("done\nSTATUS: done"))
    replies = iter(["", "done\nSTATUS: done"])
    slept: list[float] = []
    monkeypatch.setattr(ask, "REPLY_SETTLE_DELAYS_S", (0.0, 0.0))
    monkeypatch.setattr(time, "sleep", lambda seconds: slept.append(seconds))
    monkeypatch.setattr(
        ask, "_reply_text", lambda name, client, zcode: next(replies, "done\nSTATUS: done")
    )
    monkeypatch.setattr(ask, "_provider_error", lambda name, client, zcode: "")
    result = ask.settle_ask("w1", 600000, client=client_of(fake), zcode=NullZCodeAdapter())
    assert slept == [0.0]
    assert result.settled
    assert result.output.startswith("done\nSTATUS: done\nctx=")
    assert "STATUS: no_reply" not in result.output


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
    settled = ask.settle_ask("sc", 600000, client=client_of(fake), zcode=NullZCodeAdapter())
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
    result = ask.settle_ask("w1", 600000, client=client_of(fake), zcode=NullZCodeAdapter())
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
    original = herdr.snapshot_tree

    def snapshot(*args: Any, **kwargs: Any) -> str:
        clock.now += 30
        return original(*args, **kwargs)

    dispatched_at: list[int] = []

    def respond(target: str, message: str, index: int) -> subprocess.CompletedProcess[str]:
        dispatched_at.append(clock.now)
        clock.now += 5
        write_session(session, timestamped_reply("STATUS: done", iso_ts(135)))
        return completed()

    monkeypatch.setattr(herdr, "snapshot_tree", snapshot)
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
        ask.finish("w1", 600000, client=client_of(fake), zcode=NullZCodeAdapter())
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
        ask.finish("w1", 600000, client=client_of(fake), zcode=NullZCodeAdapter())
    assert state.read_archived_provider_errors("w1") == []

    brief_file.write_text("do it\n", encoding="utf-8")
    new_session = paths.run_dir / "session-fallback.jsonl"

    def spawn_fallback(name: str, slot: str, **kwargs: Any) -> str:
        state.write_model(name, "prov/m2")
        fake.agents[hd_env.target(name)].session = new_session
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


def test_settle_ask_uses_zcode_stop_timestamp_on_late_wait(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hdlib.zcode import ZCodeExecutor

    setup_zcode_agent(paths, fake, "z1")
    zdir = paths.run_dir / "z1.zcode"
    zdir.mkdir(parents=True, exist_ok=True)
    (zdir / "settled").write_text("completed\n", encoding="utf-8")
    (zdir / "turn").write_text("s1 t1\n", encoding="utf-8")
    stop_event = {
        "hookEventName": "Stop",
        "sessionId": "s1",
        "turnId": "t1",
        "responseText": "STATUS: done",
        "timestamp": iso_ts(105),
    }
    (zdir / "events.jsonl").write_text(json.dumps(stop_event) + "\n", encoding="utf-8")
    state.write_ask_start("z1", 100)
    state.write_submit_ts("z1", 100)
    state.write_turn_start("z1", 100)
    monkeypatch.setattr(ask, "time", Clock(160))
    executor = ZCodeExecutor(client=client_of(fake))
    result = ask.finish("z1", 600000, client=client_of(fake), zcode=executor)
    assert "--- timing: model=5s gates=0s" in result
    assert journal_events(paths)[-1]["reply_ts"] == 105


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


def test_settle_ask_handles_zcode_terminal_states(paths: Paths, fake: FakeHerdr) -> None:
    zcode = FakeZCode()
    adapter = cast(ZCodeAdapter, zcode)
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    state.write_role("z1", "worker")
    state.write_slot("z1", "worker")
    state.write_kind("z1", "zcode")
    state.write_cwd("z1", str(paths.repo))
    state.write_raw("z1", "fallback", "[]\n")
    zcode.settled["z1"] = "cancelled"
    cancelled = ask.finish("z1", 600000, client=client_of(fake), zcode=adapter)
    assert cancelled.startswith("STATUS: cancelled")
    state.remove("z1", "ask-end")
    marker = paths.run_dir / "z1.exit"
    marker.write_text("1\n", encoding="utf-8")
    zcode.settled["z1"] = "running"
    zcode.exits["z1"] = str(marker)
    exited = ask.finish("z1", 600000, client=client_of(fake), zcode=adapter)
    assert exited == "STATUS: tui_exited"
    state.remove("z1", "ask-end")
    zcode.settled["z1"] = "completed"
    zcode.exits.pop("z1")
    zcode.replies["z1"] = "done\nSTATUS: done"
    completed = ask.finish("z1", 600000, client=client_of(fake), zcode=adapter)
    assert "done" in completed
    assert "ctx=7k" in completed
    assert state.exists("z1", "ask-end")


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
            ask.settle_ask("w1", 600000, client=client_of(fake), zcode=NullZCodeAdapter())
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


def test_cmd_wait_runs_the_batch_concurrently_and_settles_in_order(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    barrier = threading.Barrier(2)
    seen: list[str] = []
    seen_lock = threading.Lock()

    def blocked(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any = None,
        cancelled: Any = None,
    ) -> str:
        with seen_lock:
            seen.append(name)
        barrier.wait(timeout=5)
        return "timeout"

    monkeypatch.setattr(wait, "_wait_state", blocked)
    output = wait.cmd_wait(["a", "b"], client_of(fake), NullZCodeAdapter())
    assert sorted(seen) == ["a", "b"]
    assert output.index("=== a ===") < output.index("=== b ===")
    assert output.count("STATUS: still_working") == 2


def test_cmd_wait_any_settles_the_first_finish_and_cancels_pending(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "a")
    ready = setup_agent(paths, fake, "b")
    write_session(ready, pi_reply("ready b\nSTATUS: done"))
    a_registered = threading.Event()
    cancelled_names: list[str] = []

    class Handle:
        def __init__(self, name: str) -> None:
            self.name = name
            self.done = threading.Event()

        def poll(self) -> int | None:
            return 0 if self.done.is_set() else None

        def wait(self, timeout: float | None = None) -> int:
            self.done.wait(timeout=5)
            self.done.set()
            return 0 if self.name == "b" else 143

        def terminate(self) -> None:
            cancelled_names.append(self.name)
            self.done.set()

        def kill(self) -> None:
            self.done.set()

        def cancel(self, grace_s: float = 5.0) -> None:
            self.done.set()

    def wait_state(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any,
        cancelled: threading.Event,
    ) -> str:
        handle = Handle(name)
        handles.add(name, handle)
        if name == "a":
            a_registered.set()
            handle.done.wait(timeout=15)
            return "timeout"
        assert a_registered.wait(timeout=15)
        return "ready"

    monkeypatch.setattr(wait, "_wait_state", wait_state)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake), NullZCodeAdapter())
    assert output.startswith("=== b ===\n")
    assert "ready b\nSTATUS: done" in output
    assert output.endswith("--- still_working: a")
    assert "=== a ===" not in output
    assert cancelled_names == ["a"]
    assert not state.exists("a", "ask-end")


def test_cmd_wait_any_ignores_a_timeout_while_another_agent_runs(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "a")
    ready = setup_agent(paths, fake, "b")
    write_session(ready, pi_reply("ready b\nSTATUS: done"))
    timed_out = threading.Event()
    cancelled_names: list[str] = []

    class Handle:
        def __init__(self, name: str) -> None:
            self.name = name
            self.done = threading.Event()

        def poll(self) -> int | None:
            return 0 if self.done.is_set() else None

        def wait(self, timeout: float | None = None) -> int:
            self.done.wait(timeout=5)
            self.done.set()
            return 0 if self.name == "b" else 143

        def terminate(self) -> None:
            self.done.set()

        def kill(self) -> None:
            self.done.set()

        def cancel(self, grace_s: float = 5.0) -> None:
            cancelled_names.append(self.name)
            self.done.set()

    def wait_state(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any,
        cancelled: threading.Event,
    ) -> str:
        handle = Handle(name)
        handles.add(name, handle)
        if name == "a":
            timed_out.set()
            return "timeout"
        assert timed_out.wait(timeout=5)
        time.sleep(0.2)
        return "ready"

    monkeypatch.setattr(wait, "_wait_state", wait_state)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake), NullZCodeAdapter())
    assert cancelled_names == []
    assert output.startswith("=== b ===\n")
    assert output.endswith("--- still_working: a")


def test_cmd_wait_any_falls_back_to_the_batch_verdict(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "a")
    setup_agent(paths, fake, "b")

    def timeout_state(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any,
        cancelled: threading.Event,
    ) -> str:
        return "timeout"

    monkeypatch.setattr(wait, "_wait_state", timeout_state)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake), NullZCodeAdapter())
    assert output.count("=== a ===") == 1
    assert output.count("=== b ===") == 1
    assert output.count("STATUS: still_working") == 2
    assert "--- still_working:" not in output


def test_cmd_wait_any_with_one_name_delegates_to_wait_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, int]] = []

    def fake_wait_one(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
    ) -> str:
        seen.append((name, timeout))
        return f"single {name}"

    monkeypatch.setattr(wait, "wait_one", fake_wait_one)
    client = cast(HerdrClient, object())
    zcode = NullZCodeAdapter()
    assert wait.cmd_wait(["--any", "a", "--timeout", "1000"], client, zcode) == "single a"
    assert seen == [("a", 1000)]


def test_cmd_wait_any_preserves_a_ready_race_during_cancellation(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = setup_agent(paths, fake, "a")
    second = setup_agent(paths, fake, "b")
    write_session(first, pi_reply("ready a\nSTATUS: done"))
    write_session(second, pi_reply("ready b\nSTATUS: done"))
    b_started = threading.Event()

    def wait_state(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any,
        cancelled: threading.Event,
    ) -> str:
        if name == "b":
            b_started.set()
            assert cancelled.wait(timeout=5)
            return "ready"
        assert b_started.wait(timeout=5)
        return "ready"

    monkeypatch.setattr(wait, "_wait_state", wait_state)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake), NullZCodeAdapter())
    assert "=== a ===" in output
    assert "=== b ===" in output
    assert "--- still_working:" not in output


def test_cmd_wait_any_keeps_an_autofix_timeout_winner_in_still_working_footer(
    paths: Paths, fake: FakeHerdr, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup_agent(paths, fake, "a")
    setup_agent(paths, fake, "b")
    state.write_ask_start("a", 100)
    state.write_ask_start("b", 100)

    def wait_phase(
        names: Sequence[str],
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
        handles: Any,
        cancelled: threading.Event,
        stop: dict[str, int],
        wait_any: bool = False,
    ) -> dict[str, str]:
        return {"a": "ready", "b": "still_working"}

    def fake_finish(
        name: str,
        timeout: int,
        *,
        client: HerdrClient,
        zcode: Any,
    ) -> str:
        return "STATUS: still_working\nctx=10k elapsed=1s\na was sent an autofix round"

    monkeypatch.setattr(wait, "_wait_phase", wait_phase)
    monkeypatch.setattr(wait, "finish", fake_finish)
    output = wait.cmd_wait(["--any", "a", "b"], client_of(fake), NullZCodeAdapter())
    assert "=== a ===" in output
    assert output.endswith("--- still_working: a b")


def test_cmd_wait_isolates_a_broken_agent_and_returns_one(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    broken = setup_agent(paths, fake, "a")
    healthy = setup_agent(paths, fake, "b")
    broken.unlink()
    write_session(healthy, pi_reply("healthy b\nSTATUS: done"))
    with pytest.raises(SystemExit) as raised:
        wait.cmd_wait(["a", "b"], client_of(fake), NullZCodeAdapter())
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert "=== a ===" in captured.out
    assert "=== b ===" in captured.out
    assert "healthy b" in captured.out
    assert "no session file for a" in captured.err
    assert state.exists("b", "ask-end")


def test_cmd_wait_isolates_a_non_hd_error_and_settles_the_next_agent(
    paths: Paths, fake: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    first = setup_agent(paths, fake, "a")
    second = setup_agent(paths, fake, "b")
    write_session(first, pi_reply("broken a\nSTATUS: done"))
    write_session(second, pi_reply("healthy b\nSTATUS: done"))
    state.write_cwd("a", str(paths.tmp / "deleted-cwd"))
    state.write_check("a", "true")
    with pytest.raises(SystemExit) as raised:
        wait.cmd_wait(["a", "b"], client_of(fake), NullZCodeAdapter())
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert "=== a ===" in captured.out
    assert "=== b ===" in captured.out
    assert "healthy b" in captured.out
    assert "hd:" in captured.err
    assert "deleted-cwd" in captured.err
    assert state.exists("b", "ask-end")
    assert not state.exists("a", "ask-end")
    assert [event["name"] for event in journal_events(paths)] == ["b"]


def test_cmd_wait_rejects_duplicate_agent_names(paths: Paths, fake: FakeHerdr) -> None:
    with pytest.raises(HdError, match="duplicate agent name in wait: a"):
        wait.cmd_wait(["a", "a"], client_of(fake), NullZCodeAdapter())


SIGNAL_HERDR = """#!/usr/bin/env bash
set -u
printf '%s\\n' "$$" > "${PID_DIR}/$3.$$.pid"
case "$1 $2" in
  "agent wait")
    if [[ "$3" == stubborn-* ]]; then
      trap '' TERM INT HUP
      ( sleep 30 ) &
      printf '%s\\n' "$!" > "${PID_DIR}/$3.child.$$.pid"
      wait
    else
      exec sleep 30
    fi
    ;;
esac
exit 0
"""

WAIT_HELPER = """
import sys
from hdlib.herdr import SubprocessHerdr
from hdlib.wait import cmd_wait
from hdlib.zcode_iface import NullZCodeAdapter

cmd_wait(sys.argv[1:], SubprocessHerdr(), NullZCodeAdapter())
"""

SINGLE_WAIT_HELPER = """
import sys
from hdlib.herdr import SubprocessHerdr
from hdlib.wait import cmd_wait
from hdlib.zcode_iface import NullZCodeAdapter

cmd_wait([sys.argv[1], "--timeout", "60000"], SubprocessHerdr(), NullZCodeAdapter())
"""


@pytest.mark.parametrize(
    ("signum", "code"),
    [
        (signal.SIGTERM, 143),
        (signal.SIGINT, 130),
        (signal.SIGHUP, 129),
    ],
)
def test_single_wait_signal_reaps_a_stubborn_child(paths: Paths, signum: int, code: int) -> None:
    bin_dir = paths.tmp / f"single-signal-{signum}"
    bin_dir.mkdir()
    executable = bin_dir / "herdr"
    executable.write_text(SIGNAL_HERDR, encoding="utf-8")
    executable.chmod(0o755)
    pid_dir = paths.tmp / f"single-pids-{signum}"
    pid_dir.mkdir()
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    environment["PATH"] = str(bin_dir) + os.pathsep + environment["PATH"]
    environment["PID_DIR"] = str(pid_dir)
    process = subprocess.Popen(
        [sys.executable, "-c", SINGLE_WAIT_HELPER, "stubborn"],
        env=environment,
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if len(list(pid_dir.iterdir())) >= 2:
                break
            if process.poll() is not None:
                pytest.fail(f"single wait helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert len(list(pid_dir.iterdir())) >= 2
        started = time.monotonic()
        process.send_signal(signum)
        exit_code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    elapsed = time.monotonic() - started
    assert exit_code == code
    assert elapsed < 1.0
    pids = [int(path.read_text(encoding="utf-8")) for path in pid_dir.iterdir()]
    deadline = time.monotonic() + 2
    while any(pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [pid for pid in pids if pid_alive(pid)] == []


def test_sigterm_cancels_parallel_wait_children_including_a_stubborn_one(
    paths: Paths,
) -> None:
    bin_dir = paths.tmp / "signal-bin"
    bin_dir.mkdir()
    executable = bin_dir / "herdr"
    executable.write_text(SIGNAL_HERDR, encoding="utf-8")
    executable.chmod(0o755)
    pid_dir = paths.tmp / "pids"
    pid_dir.mkdir()
    skill_dir = Path(__file__).resolve().parents[1]
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(skill_dir) + (os.pathsep + existing if existing else "")
    environment["PATH"] = str(bin_dir) + os.pathsep + environment["PATH"]
    environment["PID_DIR"] = str(pid_dir)
    process = subprocess.Popen(
        [sys.executable, "-c", WAIT_HELPER, "a", "stubborn", "--timeout", "60000"],
        env=environment,
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            files = list(pid_dir.iterdir())
            if len(files) >= 3:
                break
            if process.poll() is not None:
                pytest.fail(f"wait helper exited early: {process.returncode}")
            time.sleep(0.01)
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    elapsed = time.monotonic() - started
    assert code == 143
    assert elapsed < 1.0
    pids = [int(path.read_text(encoding="utf-8")) for path in pid_dir.iterdir()]
    deadline = time.monotonic() + 2
    while any(pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [pid for pid in pids if pid_alive(pid)] == []


SIGNAL_LOCK_HELPER = """
import os
import signal
from hdlib import wait

handles = wait._Handles()
stop = {"code": 0}
previous = wait._install_handlers(stop, handles)
try:
    with handles._lock:
        os.kill(os.getpid(), signal.SIGTERM)
    print(stop["code"])
finally:
    wait._restore_handlers(previous)
"""

ZCANCEL_HELPER = """
import os
import time
from hdlib.herdr import SubprocessHerdr
from hdlib.wait import cmd_wait

class ZCode:
    def has_pending_request(self, name):
        return True

    def wait_turn(self, name, timeout_ms):
        with open(os.environ["ZCODE_MARKER"], "w") as handle:
            handle.write("started")
        time.sleep(timeout_ms / 1000.0)
        return "timeout"

cmd_wait(["z1", "a", "--timeout", "30000"], SubprocessHerdr(), ZCode())
"""


def test_signal_handler_does_not_acquire_the_handle_lock(paths: Paths) -> None:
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
        pytest.fail("signal handler blocked on the handle registry lock")
    assert completed_process.returncode == 0, completed_process.stderr
    assert completed_process.stdout.strip() == "143"


def test_sigterm_stops_a_parallel_zcode_waiter_and_a_herdr_child(
    paths: Paths,
) -> None:
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    state.write_kind("z1", "zcode")
    bin_dir = paths.tmp / "zcancel-bin"
    bin_dir.mkdir()
    executable = bin_dir / "herdr"
    executable.write_text(SIGNAL_HERDR, encoding="utf-8")
    executable.chmod(0o755)
    pid_dir = paths.tmp / "zcancel-pids"
    pid_dir.mkdir()
    marker = paths.tmp / "zcode.started"
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1]) + (
        os.pathsep + existing if existing else ""
    )
    environment["PATH"] = str(bin_dir) + os.pathsep + environment["PATH"]
    environment["PID_DIR"] = str(pid_dir)
    environment["ZCODE_MARKER"] = str(marker)
    process = subprocess.Popen(
        [sys.executable, "-c", ZCANCEL_HELPER],
        env=environment,
        cwd=str(paths.repo),
    )
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if marker.exists() and any(pid_dir.iterdir()):
                break
            if process.poll() is not None:
                pytest.fail(f"zcode wait helper exited early: {process.returncode}")
            time.sleep(0.01)
        assert marker.exists()
        assert any(pid_dir.iterdir())
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        code = process.wait(timeout=3)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    elapsed = time.monotonic() - started
    assert code == 143
    assert elapsed < 1.0
    pids = [int(path.read_text(encoding="utf-8")) for path in pid_dir.iterdir()]
    deadline = time.monotonic() + 2
    while any(pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert [pid for pid in pids if pid_alive(pid)] == []


SETTLE_HERDR = """#!/usr/bin/env bash
case "$1 $2" in
  "agent wait") exit 0 ;;
  "agent get")
    printf '{"result":{"agent":{"agent_status":"idle","pane_id":"p1",'
    printf '"agent_session":{"value":"%s"}}}}' "$SESSION_FILE"
    ;;
  "agent read") echo SCREEN ;;
  "pane read") echo SCREEN ;;
  *) echo '{}' ;;
esac
"""

SETTLE_CANCEL_HELPER = """
import json
import os
import signal
from hdlib.herdr import SubprocessHerdr
from hdlib.wait import cmd_wait
from hdlib.zcode_iface import NullZCodeAdapter

code = 0
signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
expected = {signum: signal.getsignal(signum) for signum in signals}
try:
    cmd_wait(["a", "b", "--timeout", "60000"], SubprocessHerdr(), NullZCodeAdapter())
except SystemExit as error:
    code = error.code if isinstance(error.code, int) else 1
finally:
    restored = all(signal.getsignal(signum) is expected[signum] for signum in signals)
    with open(os.environ["RESULT_FILE"], "w") as handle:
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
    bin_dir = paths.tmp / "settle-bin"
    bin_dir.mkdir()
    executable = bin_dir / "herdr"
    executable.write_text(SETTLE_HERDR, encoding="utf-8")
    executable.chmod(0o755)
    result_file = paths.tmp / "settle-result.json"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    environment["PATH"] = str(bin_dir) + os.pathsep + environment["PATH"]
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
    elapsed = time.monotonic() - started
    assert exit_code == 130
    assert elapsed < 5.0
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
        client=client_of(fake),
        zcode=NullZCodeAdapter(),
    )
    assert capsys.readouterr().out == "asked w1\n"
    assert state.exists("w1", "ask-start")
    cli.main(["wait", "w1"], client=client_of(fake), zcode=NullZCodeAdapter())
    captured = capsys.readouterr()
    assert "done" in captured.out
    assert "ctx=" in captured.out
    assert "=== w1 ===" not in captured.out
    assert state.exists("w1", "ask-end")
