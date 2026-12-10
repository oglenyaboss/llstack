from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import hdlib.ask as ask
import hdlib.cli as cli
import hdlib.env as hd_env
import hdlib.herdr as herdr
import hdlib.inspect as inspect
import hdlib.spawn as spawn
import hdlib.state as state
import pytest
from hdlib.config import FallbackEntry
from hdlib.errors import HdError
from hdlib.zcode_iface import NullZCodeAdapter, ZCodeAdapter

PI_CATALOG = "provider model\nprov m1\nprov m2\ncc m9\n"
SKILL_DIR = hd_env.skill_dir()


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


class FakeHerdr:
    def __init__(self, workspace: str, checkout: str, session_dir: Path) -> None:
        self.workspace = workspace
        self.checkout = checkout
        self.session_dir = session_dir
        self.session_dir.mkdir(parents=True, exist_ok=True)
        self.calls: list[list[str]] = []
        self.tabs: dict[str, list[str]] = {}
        self.panes: dict[str, dict[str, Any]] = {}
        self.agents: dict[str, dict[str, Any]] = {}
        self.screens: dict[str, str] = {}
        self.recent_error: str = ""
        self.visible_screens: dict[str, str] = {}
        self.close_failures: set[str] = set()
        self.pane_seq = 0
        self.tab_seq = 0

    def matching(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if call[: len(prefix)] == list(prefix)]

    def new_pane(self, tab: str, rows: int) -> str:
        self.pane_seq += 1
        pane = f"p{self.pane_seq}"
        self.panes[pane] = {"tab_id": tab, "rows": rows, "closed": False}
        self.tabs[tab].append(pane)
        return pane

    def run(self, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(args))
        return completed()

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["agent", "get", target])
        agent = self.agents.get(target)
        if agent is None:
            return completed(returncode=1, stderr=f"agent target {target} not found")
        return completed(json.dumps({"result": {"agent": agent}}))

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
        self.calls.append(
            [
                "agent",
                "start",
                target,
                "--kind",
                kind,
                "--pane",
                pane,
                "--timeout",
                str(timeout_ms),
                "--",
                *command,
            ]
        )
        session = self.session_dir / f"{target}.jsonl"
        if not session.exists():
            session.write_text("", encoding="utf-8")
        self.agents[target] = {
            "agent": kind,
            "agent_status": "idle",
            "pane_id": pane,
            "agent_session": {"value": str(session)},
        }
        return completed("{}")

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
        call = ["agent", "prompt", target, message]
        if wait:
            call.append("--wait")
        for value in until or ():
            call += ["--until", value]
        if timeout_ms is not None:
            call += ["--timeout", str(timeout_ms)]
        self.calls.append(call)
        return completed()

    def agent_wait(
        self, target: str, *, timeout_ms: int | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["agent", "wait", target])
        return completed()

    def agent_wait_handle(
        self, target: str, *, timeout_ms: int | None = None
    ) -> herdr.AgentWaitHandle:
        raise NotImplementedError

    def agent_read(
        self,
        target: str,
        *,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["agent", "read", target, "--source", source, "--lines", str(lines)])
        if source == "recent-unwrapped" and self.recent_error:
            return completed(returncode=1, stderr=self.recent_error)
        if source == "visible":
            if target in self.visible_screens:
                return completed(self.visible_screens[target])
            if self.recent_error:
                return completed(returncode=1, stderr="visible also failed")
        return completed(self.screens.get(target, "SCREEN\n"))

    def agent_rename(
        self, target: str, new_target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["agent", "rename", target, new_target])
        return completed()

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "get", pane])
        info = self.panes.get(pane)
        if info is None or info["closed"]:
            return completed(returncode=1, stderr=f"pane {pane} not found")
        payload = {"pane_id": pane, "tab_id": info["tab_id"], "workspace_id": self.workspace}
        return completed(json.dumps({"result": {"pane": payload}}))

    def pane_process_info(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "process-info", "--pane", pane])
        return completed(json.dumps({"result": {"process_info": {"shell_pid": 0}}}))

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
        args = ["pane", "split", "--pane", anchor, "--direction", direction, "--cwd", cwd]
        if no_focus:
            args.append("--no-focus")
        self.calls.append(args)
        anchor_info = self.panes.get(anchor)
        if anchor_info is None or anchor_info["closed"]:
            return completed(returncode=1, stderr=f"pane {anchor} not found")
        rows = int(anchor_info["rows"])
        if direction == "down":
            rows //= 2
            anchor_info["rows"] = rows
        pane = self.new_pane(str(anchor_info["tab_id"]), rows)
        return completed(json.dumps({"result": {"pane": {"pane_id": pane}}}))

    def pane_list(
        self, workspace: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "list", "--workspace", workspace])
        panes = [
            {
                "pane_id": pane,
                "tab_id": info["tab_id"],
                "scroll": {"viewport_rows": info["rows"]},
            }
            for pane, info in self.panes.items()
            if not info["closed"]
        ]
        return completed(json.dumps({"result": {"panes": panes}}))

    def pane_read(
        self, pane: str, *, source: str = "visible", timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "read", pane, "--source", source])
        return completed(self.screens.get(pane, "SCREEN TAIL\n"))

    def pane_run(
        self, pane: str, command: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "run", pane, command])
        return completed()

    def pane_wait_output(
        self,
        pane: str,
        *,
        match: str | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "wait-output", pane])
        return completed()

    def pane_send_text(
        self, pane: str, text: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "send-text", pane, text])
        return completed()

    def pane_send_keys(
        self, pane: str, *keys: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "send-keys", pane, *keys])
        return completed()

    def pane_report_agent(
        self,
        pane: str,
        *,
        source: str,
        agent: str,
        state: str,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "report-agent", pane])
        return completed()

    def pane_release_agent(
        self, pane: str, *, source: str, agent: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "release-agent", pane])
        return completed()

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["pane", "close", pane])
        if pane in self.close_failures:
            return completed(returncode=1, stderr=f"pane {pane} is busy")
        self.panes.setdefault(pane, {"tab_id": "", "rows": 0, "closed": False})["closed"] = True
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
        args = ["tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label]
        if no_focus:
            args.append("--no-focus")
        self.calls.append(args)
        self.tab_seq += 1
        tab = f"{workspace}:t{self.tab_seq}"
        self.tabs[tab] = []
        pane = self.new_pane(tab, 52)
        payload = {"tab": {"tab_id": tab}, "root_pane": {"pane_id": pane}}
        return completed(json.dumps({"result": payload}))

    def tab_get(
        self, tab: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.calls.append(["tab", "get", tab])
        return completed()

    def workspace_list(self, *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        self.calls.append(["workspace", "list"])
        entry = {"workspace_id": self.workspace, "worktree": {"checkout_path": self.checkout}}
        return completed(json.dumps({"result": {"workspaces": [entry]}}))


@dataclass(frozen=True)
class SpawnCall:
    name: str
    role: str
    cwd: str
    model: str
    thinking: str
    session: str
    slot: str
    fallback: str
    keep_ask_state: bool


@dataclass(frozen=True)
class ResumeCall:
    name: str
    cwd: str | None
    model: str | None
    thinking: str | None


class FakeZCode:
    def __init__(self) -> None:
        self.ops: list[str] = []
        self.spawn_calls: list[SpawnCall] = []
        self.resume_calls: list[ResumeCall] = []
        self.panes: dict[str, str] = {}
        self.replies: dict[str, str] = {}
        self.settled: dict[str, str] = {}
        self.pending: set[str] = set()
        self.flight: set[str] = set()
        self.saved: list[str] = []

    def validate_model(self, model: str) -> bool:
        self.ops.append("validate_model")
        return True

    def spawn(
        self,
        *,
        name: str,
        role: str,
        cwd: str,
        model: str,
        thinking: str,
        session: str,
        slot: str,
        fallback: str,
        keep_ask_state: bool,
        place: Any,
        record: Any,
    ) -> str:
        self.ops.append("spawn")
        self.spawn_calls.append(
            SpawnCall(
                name=name,
                role=role,
                cwd=cwd,
                model=model,
                thinking=thinking,
                session=session,
                slot=slot,
                fallback=fallback,
                keep_ask_state=keep_ask_state,
            )
        )
        if not self.validate_model(model):
            raise HdError(f"zcode model must be providerId/modelId: {model}")
        if session:
            raise HdError("zcode sessions are not imported with --session; use hd resume")
        pane = place(cwd)
        record(
            pane,
            name=name,
            role=role,
            harness="zcode",
            model=model,
            cwd=cwd,
            slot=slot,
            thinking=thinking,
            fallback=fallback,
            keep_ask_state=keep_ask_state,
        )
        return (
            f"spawned {name} role={role}{state.spawn_slot_suffix(slot, role)}"
            f" agent=zcode pane={pane} model={model} cwd={cwd}"
        )

    def resume(
        self,
        name: str,
        *,
        cwd: str | None,
        model: str | None,
        thinking: str | None,
        place: Any,
        record: Any,
    ) -> str:
        self.ops.append("resume")
        self.resume_calls.append(ResumeCall(name, cwd, model, thinking))
        role = state.read_role(name)
        target = cwd or state.read_cwd(name)
        pane = place(target)
        record(
            pane,
            name=name,
            role=role,
            harness="zcode",
            model=state.read_model(name),
            cwd=target,
            slot=state.read(name, "slot", role),
            thinking=state.read_thinking(name),
            fallback=state.read(name, "fallback", "[]"),
            keep_ask_state=True,
        )
        return f"spawned {name} role={role} agent=zcode pane={pane} cwd={target}"

    def pane(self, name: str) -> str:
        self.ops.append("pane")
        return self.panes.get(name, "")

    def has_pending_request(self, name: str) -> bool:
        self.ops.append("has_pending_request")
        return name in self.pending

    def in_flight(self, name: str) -> bool:
        self.ops.append("in_flight")
        return name in self.flight

    def settled_state(self, name: str) -> str:
        self.ops.append("settled_state")
        return self.settled.get(name, "")

    def exit_marker(self, name: str) -> str:
        self.ops.append("exit_marker")
        return ""

    def print_exit(self, name: str) -> str:
        self.ops.append("print_exit")
        return "STATUS: tui_exited"

    def dispatch_prompt(
        self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
    ) -> str:
        self.ops.append("dispatch_prompt")
        return ""

    def wait_turn(self, name: str, timeout_ms: int) -> str:
        self.ops.append("wait_turn")
        return "completed"

    def reply_text(self, name: str) -> str:
        self.ops.append("reply_text")
        return self.replies.get(name, "")

    def provider_error(self, name: str) -> str:
        self.ops.append("provider_error")
        return ""

    def ctx(self, name: str) -> str:
        self.ops.append("ctx")
        return "7k"

    def save_session(self, name: str) -> None:
        self.ops.append("save_session")
        self.saved.append(name)

    def log_dir(self, name: str) -> str:
        self.ops.append("log_dir")
        return str(hd_env.run_dir() / f"{name}.zcode/log")


@dataclass(frozen=True)
class Paths:
    tmp: Path
    home: Path
    cache: Path
    repo: Path
    config: Path
    session_dir: Path
    run_dir: Path
    run_root: Path


@pytest.fixture(autouse=True)
def fast_reply_settling(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ask, "REPLY_SETTLE_DELAYS_S", (0.0, 0.0))


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Paths:
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    cache = root / "cache"
    repo = root / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    (repo / "tracked.txt").write_text("original\n", encoding="utf-8")
    git(repo, "add", "tracked.txt")
    git(repo, "commit", "-qm", "init")
    config = root / "config.json"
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
        session_dir=root / "sessions",
        run_dir=cache / "herdr-delegate" / "test_p0",
        run_root=cache / "herdr-delegate",
    )


@pytest.fixture
def fake_herdr(paths: Paths) -> FakeHerdr:
    return FakeHerdr("w1", str(paths.repo), paths.session_dir)


@pytest.fixture
def fake_pi(paths: Paths, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = paths.tmp / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "pi"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(paths.tmp / 'pi.calls')!r}).write_text('\\n'.join(sys.argv[1:]))\n"
        f"sys.stdout.write({PI_CATALOG!r})\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return executable


def write_config(paths: Paths, body: object) -> None:
    paths.config.write_text(json.dumps(body), encoding="utf-8")


def spawn_pi(
    paths: Paths,
    client: FakeHerdr,
    name: str = "w1",
    slot: str = "worker",
    *,
    keep_ask_state: bool = False,
) -> str:
    return spawn.cmd_spawn(
        name,
        slot,
        client=client,
        zcode=NullZCodeAdapter(),
        keep_ask_state=keep_ask_state,
    )


def start_call(client: FakeHerdr, index: int = -1) -> list[str]:
    return client.matching("agent", "start")[index]


def command_of(call: list[str]) -> list[str]:
    return call[call.index("--") + 1 :]


def split_directions(client: FakeHerdr) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for call in client.matching("pane", "split"):
        anchor = call[call.index("--pane") + 1]
        direction = call[call.index("--direction") + 1]
        pairs.append((anchor, direction))
    return pairs


def write_reply(session: Path, text: str, tokens: int = 5000) -> None:
    record = {
        "type": "message",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": {"input": tokens, "cacheRead": 0, "cacheWrite": 0},
        },
    }
    session.write_text(json.dumps(record) + "\n", encoding="utf-8")


def no_place(cwd: str) -> str:
    return "p1"


def no_record(
    pane: str,
    *,
    name: str,
    role: str,
    harness: str,
    model: str,
    cwd: str,
    slot: str,
    thinking: str,
    fallback: str,
    keep_ask_state: bool,
) -> None:
    return None


def test_zcode_adapter_protocol_defines_the_sixteen_operations() -> None:
    expected = {
        "validate_model",
        "spawn",
        "resume",
        "pane",
        "has_pending_request",
        "in_flight",
        "settled_state",
        "exit_marker",
        "print_exit",
        "dispatch_prompt",
        "wait_turn",
        "reply_text",
        "provider_error",
        "ctx",
        "save_session",
        "log_dir",
    }
    declared = {name for name in ZCodeAdapter.__dict__ if not name.startswith("_")}
    assert declared == expected
    fake = FakeZCode()
    for operation in expected:
        assert callable(getattr(fake, operation))


def test_null_adapter_spawn_raises_not_configured() -> None:
    with pytest.raises(HdError) as raised:
        NullZCodeAdapter().spawn(
            name="w1",
            role="worker",
            cwd=str(SKILL_DIR),
            model="provA/model-a",
            thinking="",
            session="",
            slot="worker",
            fallback="[]",
            keep_ask_state=False,
            place=no_place,
            record=no_record,
        )
    assert str(raised.value) == "zcode adapter not configured"


def test_null_adapter_reads_are_neutral() -> None:
    adapter = NullZCodeAdapter()
    assert adapter.validate_model("anything")
    assert adapter.pane("w1") == ""
    assert not adapter.has_pending_request("w1")
    assert not adapter.in_flight("w1")
    assert adapter.settled_state("w1") == ""
    assert adapter.exit_marker("w1") == ""
    assert adapter.reply_text("w1") == ""
    assert adapter.provider_error("w1") == ""
    assert adapter.ctx("w1") == ""
    assert adapter.log_dir("w1") == ""


def test_cmd_spawn_pi_records_state_and_starts_agent(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    line = spawn_pi(paths, fake_herdr)
    assert line == f"spawned w1 role=worker pane=p1 model=prov/m1 cwd={paths.repo}"
    assert state.read_role("w1") == "worker"
    assert state.read_slot("w1") == "worker"
    assert state.read_kind("w1") == "pi"
    assert state.read_model("w1") == "prov/m1"
    assert state.read_cwd("w1") == str(paths.repo)
    assert state.read("w1", "fallback") == "[]"
    assert (paths.run_dir / "tab-w1").read_text(encoding="utf-8") == "w1:t1\n"
    creates = fake_herdr.matching("tab", "create")
    assert len(creates) == 1
    assert creates[0][creates[0].index("--label") + 1] == f"agents {paths.repo.name}"
    start = start_call(fake_herdr)
    assert start[2] == hd_env.target("w1")
    assert start[start.index("--kind") + 1] == "pi"
    assert start[start.index("--pane") + 1] == "p1"
    command = command_of(start)
    assert command[command.index("--model") + 1] == "prov/m1"
    assert "--thinking" not in command
    assert command[command.index("--tools") + 1] == (
        "read,grep,find,ls,bash,edit,write,tool_search,codemode"
    )
    assert command[command.index("--append-system-prompt") + 1] == str(
        SKILL_DIR / "roles" / "worker.md"
    )
    assert command[-2:] == [
        "--append-system-prompt",
        str(SKILL_DIR / "roles" / "_envelope.md"),
    ]
    assert "-e" in command
    assert "builtin:mcp" in command
    assert "builtin:tool-search" in command
    assert "builtin:codemode" in command
    assert "--no-context-files" in command


def test_cmd_spawn_pi_passes_thinking_and_session(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1", "thinking": "low"}})
    rollout = paths.tmp / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    spawn.cmd_spawn(
        "w1", "worker", client=fake_herdr, zcode=NullZCodeAdapter(), session=str(rollout)
    )
    command = command_of(start_call(fake_herdr))
    assert command[command.index("--thinking") + 1] == "low"
    assert command[command.index("--session") + 1] == str(rollout)


def test_cmd_spawn_pi_passes_extensions_to_pi_and_the_catalog(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent_dir = paths.tmp / "agent"
    state_file = agent_dir / "extensions" / "herdr-agent-state.ts"
    state_file.parent.mkdir(parents=True)
    state_file.write_text("", encoding="utf-8")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(agent_dir))
    write_config(
        paths,
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "pi_extensions": ["/x/a.ts", "~/b.ts"],
            }
        },
    )
    spawn_pi(paths, fake_herdr)
    command = command_of(start_call(fake_herdr))
    extensions = [command[index + 1] for index, value in enumerate(command) if value == "-e"]
    assert extensions == [
        "builtin:mcp",
        "builtin:tool-search",
        "builtin:codemode",
        str(state_file),
        "/x/a.ts",
        str(paths.home / "b.ts"),
    ]
    catalog = (paths.tmp / "pi.calls").read_text(encoding="utf-8")
    assert "--list-models" in catalog
    assert str(state_file) in catalog
    assert "/x/a.ts" in catalog


def test_place_pane_fills_a_two_by_two_grid(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    for index in range(5):
        spawn_pi(paths, fake_herdr, name=f"a{index}")
    assert split_directions(fake_herdr) == [
        ("p1", "right"),
        ("p1", "down"),
        ("p2", "down"),
    ]
    assert len(fake_herdr.matching("tab", "create")) == 2
    assert (paths.run_dir / "tab-w1").read_text(encoding="utf-8") == "w1:t2\n"
    assert start_call(fake_herdr, -1)[start_call(fake_herdr, -1).index("--pane") + 1] == "p5"


def test_cmd_spawn_rejects_a_non_exact_pi_model(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m9"}})
    with pytest.raises(HdError) as raised:
        spawn_pi(paths, fake_herdr)
    assert "pi has no exact model prov/m9" in str(raised.value)
    assert fake_herdr.calls == []


def test_cmd_spawn_rejects_an_unknown_slot(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    with pytest.raises(HdError) as raised:
        spawn_pi(paths, fake_herdr, slot="ghost")
    assert str(raised.value) == f"unknown slot ghost in {paths.config}"
    assert fake_herdr.calls == []


def test_cmd_spawn_pi_primary_accepts_a_zcode_fallback(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(
        paths,
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"harness": "zcode", "model": "provA/model-a"}],
            }
        },
    )
    line = spawn.cmd_spawn("w1", "worker", client=fake_herdr, zcode=NullZCodeAdapter())
    assert "pane=p1 model=prov/m1" in line
    assert json.loads(state.read("w1", "fallback")) == [
        {"harness": "zcode", "model": "provA/model-a", "thinking": ""}
    ]


def test_cmd_spawn_rejects_an_invalid_zcode_fallback_without_a_pane(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(
        paths,
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"harness": "zcode", "model": "nope"}],
            }
        },
    )
    with pytest.raises(HdError) as raised:
        spawn.cmd_spawn("w1", "worker", client=fake_herdr, zcode=NullZCodeAdapter())
    assert str(raised.value) == (
        f"slot worker fallback[0]: zcode model must be providerId/modelId ({paths.config})"
    )
    assert fake_herdr.calls == []


def test_cmd_spawn_zcode_delegates_validation_and_placement(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    write_config(
        paths,
        {"default": {"harness": "zcode", "model": "provA/model-a", "thinking": "max"}},
    )
    adapter = FakeZCode()
    line = spawn.cmd_spawn("z1", "worker", client=fake_herdr, zcode=adapter)
    assert adapter.ops == ["spawn", "validate_model"]
    assert adapter.spawn_calls[0] == SpawnCall(
        name="z1",
        role="worker",
        cwd=str(paths.repo),
        model="provA/model-a",
        thinking="max",
        session="",
        slot="worker",
        fallback="[]",
        keep_ask_state=False,
    )
    assert line == (
        f"spawned z1 role=worker agent=zcode pane=p1 model=provA/model-a cwd={paths.repo}"
    )
    assert state.read_kind("z1") == "zcode"


def test_cmd_spawn_zcode_without_an_adapter_creates_no_pane(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    write_config(paths, {"default": {"harness": "zcode", "model": "provA/model-a"}})
    with pytest.raises(HdError) as raised:
        spawn.cmd_spawn("z1", "worker", client=fake_herdr, zcode=NullZCodeAdapter())
    assert str(raised.value) == "zcode adapter not configured"
    assert fake_herdr.matching("tab", "create") == []
    assert fake_herdr.matching("pane", "split") == []


def test_cmd_spawn_codex_maps_max_thinking_to_xhigh(paths: Paths, fake_herdr: FakeHerdr) -> None:
    write_config(
        paths,
        {"default": {"harness": "codex", "model": "gpt-x", "thinking": "max"}},
    )
    line = spawn.cmd_spawn("w1", "worker", client=fake_herdr, zcode=NullZCodeAdapter())
    command = command_of(start_call(fake_herdr))
    assert 'model_reasoning_effort="xhigh"' in command
    assert command[command.index("-s") + 1] == "danger-full-access"
    assert command[command.index("-m") + 1] == "gpt-x"
    assert command[command.index("-C") + 1] == str(paths.repo)
    assert "-a" in command and command[command.index("-a") + 1] == "never"
    assert 'project_doc_fallback_filenames=["CLAUDE.md"]' in command
    assert line == (
        f"spawned w1 role=worker agent=codex pane=p1 model=gpt-x thinking=max cwd={paths.repo}"
    )
    developer = [value for value in command if value.startswith("developer_instructions=")]
    assert len(developer) == 1
    assert "# Role: worker" in json.loads(developer[0].split("=", 1)[1])
    assert "OUTPUT_FILE" in json.loads(developer[0].split("=", 1)[1])


def test_cmd_spawn_codex_scout_uses_workspace_write(paths: Paths, fake_herdr: FakeHerdr) -> None:
    write_config(
        paths,
        {"slots": {"review-a": {"role": "scout", "harness": "codex", "model": "gpt-x"}}},
    )
    line = spawn.cmd_spawn("r1", "review-a", client=fake_herdr, zcode=NullZCodeAdapter())
    command = command_of(start_call(fake_herdr))
    assert command[command.index("-s") + 1] == "workspace-write"
    assert command[command.index("--add-dir") + 1] == str(paths.run_dir)
    assert "model_reasoning_effort" not in " ".join(command)
    assert "slot=review-a" in line


def test_cmd_spawn_fresh_resets_brief_validation_and_closes_the_ask(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    paths.run_dir.mkdir(parents=True)
    state.touch_brief_validated("w1")
    state.write_out("w1", "docs/out.md")
    state.write_ask_start("w1", 100)
    state.write_base("w1", "abc")
    state.write_scope("w1", ["src/a"])
    state.write_check("w1", "just check")
    state.write_head("w1", "deadbeef")
    spawn_pi(paths, fake_herdr)
    assert not state.brief_validated("w1")
    assert state.read_ask_end("w1") is not None
    assert state.read_out("w1") == "docs/out.md"
    assert state.read_base("w1") == "abc"
    assert state.read_scope("w1") == ["src/a"]
    assert state.read_check("w1") == "just check"
    assert state.read_head("w1") == "deadbeef"


def test_cmd_spawn_keep_ask_state_preserves_every_marker(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    paths.run_dir.mkdir(parents=True)
    state.touch_brief_validated("w1")
    state.write_out("w1", "docs/out.md")
    state.write_ask_start("w1", 100)
    state.write_base("w1", "abc")
    state.write_scope("w1", ["src/a"])
    state.write_check("w1", "just check")
    state.write_head("w1", "deadbeef")
    spawn_pi(paths, fake_herdr, keep_ask_state=True)
    assert state.brief_validated("w1")
    assert not state.exists("w1", "ask-end")
    assert state.read_out("w1") == "docs/out.md"
    assert state.read_base("w1") == "abc"
    assert state.read_scope("w1") == ["src/a"]
    assert state.read_check("w1") == "just check"
    assert state.read_head("w1") == "deadbeef"


def test_cmd_stop_saves_session_closes_pane_and_ends_the_ask(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    state.write_ask_start("w1", 1000)
    state.write_mark("w1", "session", 3)
    line = spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    session = fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"]
    assert line == "stopped w1 (p1); bring back with: hd resume w1"
    assert state.read_session("w1") == session
    assert fake_herdr.panes["p1"]["closed"] is True
    assert fake_herdr.matching("pane", "close") == [["pane", "close", "p1"]]
    assert not state.exists("w1", "mark")
    assert state.read_ask_end("w1") is not None


def test_cmd_stop_leaves_ask_end_alone_without_an_open_ask(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    state.remove("w1", "ask-start")
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert not state.exists("w1", "ask-end")
    spawn_pi(paths, fake_herdr, name="w2")
    state.write_ask_start("w2", 10)
    state.write_ask_end("w2", 5)
    spawn.cmd_stop("w2", client=fake_herdr, zcode=NullZCodeAdapter())
    assert state.read_ask_end("w2") == 5


def test_cmd_stop_keeps_state_when_the_pane_close_fails(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    state.write_ask_start("w1", 1000)
    state.write_mark("w1", "session", 3)
    fake_herdr.close_failures.add("p1")
    with pytest.raises(HdError) as raised:
        spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert "p1" in str(raised.value)
    assert state.exists("w1", "mark")
    assert not state.exists("w1", "ask-end")
    assert fake_herdr.panes["p1"]["closed"] is False
    assert fake_herdr.matching("pane", "close")[-1] == ["pane", "close", "p1"]


def test_cmd_stop_zcode_saves_the_session_and_requires_a_pane(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    paths.run_dir.mkdir(parents=True)
    state.write_role("z1", "worker")
    state.write_kind("z1", "zcode")
    adapter = FakeZCode()
    adapter.panes["z1"] = "p9"
    line = spawn.cmd_stop("z1", client=fake_herdr, zcode=adapter)
    assert adapter.saved == ["z1"]
    assert line == "stopped z1 (p9); bring back with: hd resume z1"
    assert state.read_session("z1") == str(paths.run_dir / "z1.zcode/events.jsonl")
    with pytest.raises(HdError) as raised:
        spawn.cmd_stop("z1", client=fake_herdr, zcode=FakeZCode())
    assert str(raised.value) == "no pane for z1"


def test_cmd_resume_restores_saved_flags_and_the_raw_fallback(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1", "thinking": "low"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    session = state.read_session("w1")
    other = paths.tmp / "other"
    other.mkdir()
    state.write_cwd("w1", str(other))
    state.write_model("w1", "prov/m2")
    state.write("w1", "thinking", "")
    saved_fallback = '[{"harness":"codex","model":"gpt-x","thinking":"max"}]'
    state.write_raw("w1", "fallback", saved_fallback)
    fake_herdr.calls.clear()
    line = spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert line == f"spawned w1 role=worker pane=p2 model=prov/m2 cwd={other}"
    command = command_of(start_call(fake_herdr))
    assert command[command.index("--session") + 1] == session
    assert command[command.index("--model") + 1] == "prov/m2"
    assert "--thinking" not in command
    creates = fake_herdr.matching("tab", "create")
    assert creates[-1][creates[-1].index("--cwd") + 1] == str(other)
    assert state.read("w1", "fallback") == saved_fallback
    assert state.read_cwd("w1") == str(other)


def test_cmd_resume_falls_back_to_the_saved_role_for_a_gone_slot(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(
        paths,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"custom": {"role": "worker", "model": "prov/m2"}},
        },
    )
    spawn_pi(paths, fake_herdr, slot="custom")
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    line = spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert line == f"spawned w1 role=worker pane=p2 model=prov/m2 cwd={paths.repo}"
    assert state.read_slot("w1") == "worker"


def test_cmd_resume_restores_the_saved_thinking(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1", "thinking": "high"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    command = command_of(start_call(fake_herdr, -1))
    assert command[command.index("--thinking") + 1] == "high"


def test_cmd_resume_restores_the_saved_agent_over_the_config(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    write_config(paths, {"default": {"harness": "codex", "model": "gpt-x"}})
    spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    start = start_call(fake_herdr, -1)
    assert start[start.index("--kind") + 1] == "pi"
    assert state.read_kind("w1") == "pi"
    assert command_of(start)[command_of(start).index("--model") + 1] == "prov/m1"


def test_cmd_resume_requires_an_existing_session_file(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    state.write_session("w1", str(paths.tmp / "missing.jsonl"))
    with pytest.raises(HdError) as raised:
        spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert str(raised.value) == "no stopped session for w1"


def test_cmd_resume_pi_validates_cwd_against_session_header(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    session = Path(state.read_session("w1"))
    orig = paths.repo
    other = paths.tmp / "other"
    other.mkdir()
    session.write_text(json.dumps({"type": "session", "cwd": str(orig)}) + "\n", encoding="utf-8")
    state.write_cwd("w1", str(other))
    with pytest.raises(HdError) as raised:
        spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter(), cwd=str(other))
    assert str(orig) in str(raised.value)
    spawn.cmd_resume("w1", client=fake_herdr, zcode=NullZCodeAdapter(), cwd=str(orig))
    assert state.read_cwd("w1") == str(orig.resolve())


def test_cmd_resume_pi_symlink_alias_persists_canonical_pinned_cwd(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    session = Path(state.read_session("w1"))
    session.write_text(
        json.dumps({"type": "session", "cwd": str(paths.repo)}) + "\n", encoding="utf-8"
    )
    subdir = paths.repo / "subdir"
    subdir.mkdir()
    other = paths.tmp / "other"
    other.mkdir()
    (other / "link").symlink_to(subdir, target_is_directory=True)
    spawn.cmd_resume(
        "w1", client=fake_herdr, zcode=NullZCodeAdapter(), cwd=str(other / "link" / "..")
    )
    assert state.read_cwd("w1") == str(paths.repo.resolve())
    assert state.read_cwd("w1") != str(other)


def test_cmd_resume_zcode_passes_only_overrides_and_preserves_state(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    paths.run_dir.mkdir(parents=True)
    state.write_role("z1", "worker")
    state.write_kind("z1", "zcode")
    state.write_slot("z1", "worker")
    state.write_model("z1", "provA/model-a")
    state.write_thinking("z1", "low")
    state.write_raw("z1", "fallback", '[{"harness":"pi","model":"prov/m1","thinking":"low"}]')
    state.touch_brief_validated("z1")
    state.write_ask_start("z1", 7)
    adapter = FakeZCode()
    line = spawn.cmd_resume(
        "z1", client=fake_herdr, zcode=adapter, thinking="max", cwd=str(paths.repo)
    )
    assert adapter.resume_calls == [ResumeCall("z1", str(paths.repo), None, "max")]
    assert adapter.ops == ["resume"]
    assert line == f"spawned z1 role=worker agent=zcode pane=p1 cwd={paths.repo}"
    assert state.brief_validated("z1")
    assert not state.exists("z1", "ask-end")
    assert state.read("z1", "fallback") == ('[{"harness":"pi","model":"prov/m1","thinking":"low"}]')
    assert state.read_model("z1") == "provA/model-a"


def test_cmd_ls_reports_each_live_agent(paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path) -> None:
    write_config(
        paths,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"review-a": {"role": "scout", "model": "prov/m2"}},
        },
    )
    spawn_pi(paths, fake_herdr)
    spawn_pi(paths, fake_herdr, name="r1", slot="review-a")
    session = Path(fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"])
    write_reply(session, "hi")
    fake_herdr.agents[hd_env.target("w1")]["agent_status"] = "working"
    assert inspect.cmd_ls(client=fake_herdr) == (
        "r1 scout slot=review-a idle p2 ctx= model=prov/m2\n"
        "w1 worker working p1 ctx=5k model=prov/m1"
    )
    del fake_herdr.agents[hd_env.target("r1")]
    assert inspect.cmd_ls(client=fake_herdr) == ("w1 worker working p1 ctx=5k model=prov/m1")


def test_cmd_diff_prints_the_tree_diff_against_the_snapshot(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    state.write_base("w1", herdr.snapshot_tree(str(paths.repo)))
    (paths.repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    result = inspect.cmd_diff("w1")
    assert result.returncode == 0
    assert result.stderr == b""
    assert b"-original\n" in result.stdout
    assert b"+changed\n" in result.stdout
    assert b"tracked.txt" in result.stdout
    assert inspect.cmd_diff("w1", "--name-only").stdout == b"tracked.txt\n"


def test_cmd_diff_requires_a_snapshot(paths: Paths) -> None:
    state.write_cwd("w1", str(paths.repo))
    with pytest.raises(HdError) as raised:
        inspect.cmd_diff("w1")
    assert str(raised.value) == "no snapshot for w1 (cwd is not a git tree)"


def test_cmd_peek_reads_recent_lines(paths: Paths, fake_herdr: FakeHerdr) -> None:
    fake_herdr.screens[hd_env.target("w1")] = "screen body\n"
    assert inspect.cmd_peek("w1", 5, client=fake_herdr) == "screen body\n"
    call = fake_herdr.matching("agent", "read")[-1]
    assert call[call.index("--lines") + 1] == "5"
    assert call[call.index("--source") + 1] == "recent-unwrapped"


def test_cmd_peek_falls_back_to_the_visible_screen(paths: Paths, fake_herdr: FakeHerdr) -> None:
    target = hd_env.target("w1")
    fake_herdr.recent_error = "no recent output"
    fake_herdr.visible_screens[target] = "LIVE\n"
    assert inspect.cmd_peek("w1", 5, client=fake_herdr) == "LIVE\n"
    calls = fake_herdr.matching("agent", "read")
    assert [call[call.index("--source") + 1] for call in calls] == [
        "recent-unwrapped",
        "visible",
    ]


def test_screen_tail_falls_back_to_the_visible_screen(paths: Paths, fake_herdr: FakeHerdr) -> None:
    fake_herdr.recent_error = "no recent output"
    fake_herdr.visible_screens[hd_env.target("w1")] = "LIVE\n"
    assert inspect.screen_tail("w1", client=fake_herdr, zcode=NullZCodeAdapter()) == "LIVE\n"


def test_cmd_peek_keeps_the_primary_error_when_both_sources_fail(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    fake_herdr.recent_error = "no agent w1"
    with pytest.raises(HdError, match="no agent w1"):
        inspect.cmd_peek("w1", 5, client=fake_herdr)
    assert len(fake_herdr.matching("agent", "read")) == 2


def test_cmd_note_appends_a_compact_journal_event(paths: Paths) -> None:
    state.write_role("w1", "worker")
    state.write_cwd("w1", str(paths.repo))
    line = inspect.cmd_note("w1", "root cause")
    assert line == f"noted in {paths.run_root / 'journal.jsonl'}"
    raw = (paths.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert '"event": "note"' not in raw
    event = json.loads(raw)
    assert event["event"] == "note"
    assert event["name"] == "w1"
    assert event["role"] == "worker"
    assert event["text"] == "root cause"
    assert event["project"] == str(paths.repo)


def test_cmd_friction_appends_a_compact_journal_event(paths: Paths) -> None:
    line = inspect.cmd_friction("brief gate rejected Removes")
    assert line == f"recorded friction in {paths.run_root / 'journal.jsonl'}"
    raw = (paths.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert '"event": ' not in raw
    event = json.loads(raw)
    assert event["event"] == "friction"
    assert event["text"] == "brief gate rejected Removes"
    assert event["project"] == str(paths.repo)
    assert "name" not in event
    assert not list(paths.run_dir.glob("*.role"))


def test_print_result_prints_the_reply_and_ctx(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    session = Path(fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"])
    write_reply(session, "done")
    assert inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter()) == (
        "done\nctx=5k"
    )


def test_print_result_marks_unsettled_ask(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    session = Path(fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"])
    write_reply(session, "done")
    state.write_ask_start("w1", 100)
    unsettled = inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert unsettled.endswith("[unsettled — run hd wait w1]")
    state.write_ask_end("w1", 101)
    settled = inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert "[unsettled" not in settled
    assert settled == "done\nctx=5k"


def test_print_result_skips_entries_before_the_mark(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    session = Path(fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"])
    old = {
        "type": "message",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "old"}]},
    }
    new = {
        "type": "message",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "new"}],
            "usage": {"input": 2000, "cacheRead": 0, "cacheWrite": 0},
        },
    }
    session.write_text(json.dumps(old) + "\n" + json.dumps(new) + "\n", encoding="utf-8")
    state.write_mark("w1", str(session), 1)
    assert inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter()) == (
        "new\nctx=2k"
    )


def test_print_result_falls_back_to_the_screen_tail(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    fake_herdr.screens[hd_env.target("w1")] = "SCREEN\n"
    assert inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter()) == (
        "STATUS: no_reply\n--- screen tail:\nSCREEN\n"
    )


def test_print_result_no_reply_marks_unsettled_ask(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    state.write_ask_start("w1", 100)
    result = inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert "STATUS: no_reply" in result
    assert result.endswith("[unsettled — run hd wait w1]")


def test_install_md_scopes_check_to_worker_briefs() -> None:
    lines = (SKILL_DIR.parents[1] / "INSTALL.md").read_text(encoding="utf-8").splitlines()
    assert "worker brief's Check" in lines[29]


def test_print_result_requires_a_session_file(paths: Paths, fake_herdr: FakeHerdr) -> None:
    paths.run_dir.mkdir(parents=True)
    with pytest.raises(HdError) as raised:
        inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert str(raised.value) == "no session file for w1"


def test_print_result_respects_a_legacy_one_line_mark(
    paths: Paths, fake_herdr: FakeHerdr, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    session = Path(fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"])
    write_reply(session, "stale")
    (paths.run_dir / "w1.mark").write_text(f"{session} 1\n", encoding="utf-8")
    assert inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter()) == (
        "STATUS: no_reply\n--- screen tail:\nSCREEN\n"
    )
    fresh = {
        "type": "message",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "fresh"}],
            "usage": {"input": 3000, "cacheRead": 0, "cacheWrite": 0},
        },
    }
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(fresh) + "\n")
    result = inspect.print_result("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    assert "fresh" in result
    assert "stale" not in result
    assert result.endswith("ctx=3k")


def test_print_result_uses_the_adapter_ctx_for_zcode(paths: Paths, fake_herdr: FakeHerdr) -> None:
    paths.run_dir.mkdir(parents=True)
    state.write_kind("z1", "zcode")
    adapter = FakeZCode()
    adapter.replies["z1"] = "done"
    assert inspect.print_result("z1", client=fake_herdr, zcode=adapter) == "done\nctx=7k"
    assert "ctx" in adapter.ops


def test_print_result_reads_the_zcode_pane_screen(paths: Paths, fake_herdr: FakeHerdr) -> None:
    paths.run_dir.mkdir(parents=True)
    state.write_kind("z1", "zcode")
    adapter = FakeZCode()
    adapter.panes["z1"] = "p9"
    fake_herdr.panes["p9"] = {"tab_id": "w1:t1", "rows": 52, "closed": False}
    fake_herdr.screens["p9"] = "ZCODE\n"
    assert inspect.print_result("z1", client=fake_herdr, zcode=adapter) == (
        "STATUS: no_reply\n--- screen tail:\nZCODE\n"
    )
    adapter.panes.pop("z1")
    assert inspect.print_result("z1", client=fake_herdr, zcode=adapter) == (
        "STATUS: no_reply\n--- screen tail:\nSCREEN TAIL"
    )


def test_cli_usage_without_a_command(
    paths: Paths, fake_herdr: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in ([], ["bogus"]):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, client=fake_herdr, zcode=NullZCodeAdapter())
        assert raised.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == cli.USAGE
        assert captured.err == ""
    lines = cli.USAGE.splitlines()
    assert lines[0] == (
        "hd spawn <name> <slot> [--agent pi|codex|zcode] [--cwd DIR | --wt NAME]"
        " [--model M] [--thinking T] [--session FILE]"
    )
    assert lines[2] == "hd wait [--any] <name...> [--timeout MS]"
    assert lines[-1] == (
        "slots: config $HD_CONFIG or ~/.config/hd/config.json; built in:"
        " sidekick worker scout reviewer researcher"
    )
    assert "hd wt create" in cli.USAGE
    assert "--no-setup" in cli.USAGE
    assert "hd wt setup" in cli.USAGE
    assert "hd wt ls" in cli.USAGE
    assert "hd wt rm" in cli.USAGE
    assert cli.USAGE.endswith("\n")


def test_cmd_ask_counts_only_lf_bytes_for_session_mark(paths: Paths, fake_herdr: FakeHerdr) -> None:
    paths.run_dir.mkdir(parents=True)
    session = paths.session_dir / "w1.jsonl"
    write_reply(session, "stale")
    session.write_bytes(session.read_bytes().rstrip(b"\n") + b"\r\n\r")
    fake_herdr.agents[hd_env.target("w1")] = {
        "agent_status": "idle",
        "agent_session": {"value": str(session)},
    }
    assert ask.cmd_ask(["w1", "test prompt", "--no-wait"], fake_herdr, NullZCodeAdapter()) == (
        "asked w1"
    )
    assert state.read_mark("w1") == (str(session), 1)


def test_settle_ask_sends_utf8_autofix_for_raw_outside_path(
    paths: Paths, fake_herdr: FakeHerdr
) -> None:
    paths.run_dir.mkdir(parents=True)
    blob = git(paths.repo, "hash-object", "-w", "tracked.txt").strip().encode("ascii")
    tree = (
        subprocess.run(
            ["git", "mktree", "-z"],
            cwd=paths.repo,
            input=b"100644 blob " + blob + b"\tcaf\xe9.md\0",
            capture_output=True,
            check=True,
        )
        .stdout.decode("ascii")
        .strip()
    )
    state.write_base("w1", tree)
    state.write_scope("w1", ["tracked.txt"])
    state.write_autofix("w1", 1)
    session = paths.session_dir / "w1.jsonl"
    write_reply(session, "STATUS: done")
    fake_herdr.agents[hd_env.target("w1")] = {
        "agent_status": "idle",
        "agent_session": {"value": str(session)},
    }

    assert ask.settle_ask("w1", 1000, client=fake_herdr, zcode=NullZCodeAdapter()).settled
    [prompt] = fake_herdr.matching("agent", "prompt")
    assert b"Files changed outside Scope: caf\xef\xbf\xbd.md." in prompt[3].encode("utf-8")
    assert (paths.run_dir / "w1.outside").read_bytes() == b"caf\xe9.md\n"


def test_cli_dispatches_spawn_stop_resume_and_ls(
    paths: Paths,
    fake_herdr: FakeHerdr,
    fake_pi: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    cli.main(["spawn", "w1", "worker"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == (
        f"spawned w1 role=worker pane=p1 model=prov/m1 cwd={paths.repo}\n"
    )
    cli.main(["ls"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == "w1 worker idle p1 ctx= model=prov/m1\n"
    cli.main(["stop", "w1"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == "stopped w1 (p1); bring back with: hd resume w1\n"
    cli.main(["resume", "w1"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == (
        f"spawned w1 role=worker pane=p2 model=prov/m1 cwd={paths.repo}\n"
    )


def test_cli_dispatches_result_diff_peek_and_note(
    paths: Paths,
    fake_herdr: FakeHerdr,
    fake_pi: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    session = Path(fake_herdr.agents[hd_env.target("w1")]["agent_session"]["value"])
    write_reply(session, "hello")
    cli.main(["result", "w1"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == "hello\nctx=5k\n"
    fake_herdr.screens[hd_env.target("w1")] = "peek body\n"
    cli.main(["peek", "w1", "7"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == "peek body\n"
    assert fake_herdr.matching("agent", "read")[-1][-1] == "7"
    state.write_base("w1", herdr.snapshot_tree(str(paths.repo)))
    (paths.repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    cli.main(["diff", "w1", "--name-only"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == "tracked.txt\n"
    cli.main(["note", "w1", "root cause"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert capsys.readouterr().out == f"noted in {paths.run_root / 'journal.jsonl'}\n"


def test_cli_dispatches_friction_without_spawning_an_agent(
    paths: Paths,
    fake_herdr: FakeHerdr,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(
        ["friction", "brief gate rejected Removes"],
        client=fake_herdr,
        zcode=NullZCodeAdapter(),
    )
    assert capsys.readouterr().out == (f"recorded friction in {paths.run_root / 'journal.jsonl'}\n")
    assert fake_herdr.matching("agent", "prompt") == []
    assert not list(paths.run_dir.glob("*.role"))
    raw = (paths.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(raw)["text"] == "brief gate rejected Removes"


def test_cli_friction_requires_one_non_blank_text_argument(
    paths: Paths,
    fake_herdr: FakeHerdr,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (["friction"], ["friction", "   "], ["friction", "a", "b"]):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, client=fake_herdr, zcode=NullZCodeAdapter())
        assert raised.value.code == 2
        assert capsys.readouterr().out == cli.USAGE
        assert "hd friction <text>" in cli.USAGE
    assert not (paths.run_root / "journal.jsonl").exists()


@pytest.mark.parametrize(
    ("args", "content", "status", "expected"),
    [
        pytest.param([], b"caf\xe9\r\n", 0, b"+caf\xe9\r\n", id="raw-patch"),
        pytest.param(["--exit-code"], b"caf\xe9\n", 1, b"+caf\xe9\n", id="exit-code"),
        pytest.param(["--exit-code"], b"changed\n", 1, b"+changed\n", id="exit-code-ascii"),
        pytest.param(
            ["--check"], b"changed \n", 2, b"tracked.txt:1: trailing whitespace.", id="check"
        ),
        pytest.param(["--name-only", "-z"], b"changed\n", 0, b"tracked.txt\0", id="nul-list"),
    ],
)
def test_cli_diff_preserves_git_output_and_status(
    paths: Paths,
    fake_herdr: FakeHerdr,
    capsysbinary: pytest.CaptureFixture[bytes],
    args: list[str],
    content: bytes,
    status: int,
    expected: bytes,
) -> None:
    state.write_base("w1", herdr.snapshot_tree(paths.repo))
    (paths.repo / "tracked.txt").write_bytes(content)
    argv = ["diff", "w1", *args]
    if status:
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, client=fake_herdr, zcode=NullZCodeAdapter())
        assert raised.value.code == status
    else:
        cli.main(argv, client=fake_herdr, zcode=NullZCodeAdapter())
    captured = capsysbinary.readouterr()
    assert captured.err == b""
    if "-z" in args:
        assert captured.out == expected
    else:
        assert expected in captured.out
        if "--check" not in args:
            assert b"-original\n" in captured.out


def test_cli_diff_forwards_git_stderr_and_fatal_status(
    paths: Paths, fake_herdr: FakeHerdr, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    missing = "missing-diff-base"
    state.write_base("w1", missing)
    direct = subprocess.run(
        ["git", "diff", missing, herdr.snapshot_tree(paths.repo)], capture_output=True
    )
    assert direct.returncode == 128
    assert b"ambiguous argument 'missing-diff-base'" in direct.stderr
    with pytest.raises(SystemExit) as raised:
        cli.main(["diff", "w1"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert raised.value.code == 128
    captured = capsysbinary.readouterr()
    assert captured.err == direct.stderr
    assert captured.out == b""


def test_cli_passes_ask_and_wait_arguments_to_the_handlers(
    paths: Paths, fake_herdr: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    received: list[list[str]] = []

    def handler(arguments: Sequence[str], client: Any, zcode: Any) -> str:
        received.append(list(arguments))
        return f"handled {arguments[0]}"

    cli.main(
        ["ask", "w1", "brief", "--timeout", "5"],
        client=fake_herdr,
        zcode=NullZCodeAdapter(),
        ask=handler,
    )
    assert capsys.readouterr().out == "handled w1\n"
    cli.main(
        ["wait", "w1", "w2", "--timeout", "5"],
        client=fake_herdr,
        zcode=NullZCodeAdapter(),
        wait=handler,
    )
    assert capsys.readouterr().out == "handled w1\n"
    assert received == [["w1", "brief", "--timeout", "5"], ["w1", "w2", "--timeout", "5"]]


def test_cli_default_ask_and_wait_dispatch(
    paths: Paths,
    fake_herdr: FakeHerdr,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hdlib.ask as ask_module
    import hdlib.wait as wait_module

    received: list[tuple[str, list[str]]] = []

    def fake_ask(arguments: Sequence[str], client: Any, zcode: Any) -> str:
        received.append(("ask", list(arguments)))
        return "asked"

    def fake_wait(arguments: Sequence[str], client: Any, zcode: Any) -> str:
        received.append(("wait", list(arguments)))
        return "waited"

    monkeypatch.setattr(ask_module, "cmd_ask", fake_ask)
    monkeypatch.setattr(wait_module, "cmd_wait", fake_wait)
    cli.main(["ask", "w1", "hi", "--no-wait"], client=fake_herdr, zcode=NullZCodeAdapter())
    cli.main(["wait", "w1"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert received == [
        ("ask", ["w1", "hi", "--no-wait"]),
        ("wait", ["w1"]),
    ]
    assert capsys.readouterr().out == "asked\nwaited\n"


def test_cli_reports_hd_errors_on_stderr(
    paths: Paths, fake_herdr: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["stop", "w1"], client=fake_herdr, zcode=NullZCodeAdapter())
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "hd: no pane for w1\n"


def test_cli_passes_spawn_flags_through(
    paths: Paths, fake_herdr: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    cli.main(
        [
            "spawn",
            "w1",
            "worker",
            "--agent",
            "codex",
            "--model",
            "gpt-x",
            "--thinking",
            "max",
            "--cwd",
            str(paths.repo),
        ],
        client=fake_herdr,
        zcode=NullZCodeAdapter(),
    )
    assert capsys.readouterr().out.startswith(
        f"spawned w1 role=worker agent=codex pane=p1 model=gpt-x thinking=max cwd={paths.repo}"
    )
    command = command_of(start_call(fake_herdr))
    assert 'model_reasoning_effort="xhigh"' in command


def test_cli_passes_resume_flags_through(
    paths: Paths,
    fake_herdr: FakeHerdr,
    fake_pi: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_herdr)
    spawn.cmd_stop("w1", client=fake_herdr, zcode=NullZCodeAdapter())
    capsys.readouterr()
    cli.main(["resume", "w1", "--model", "prov/m2"], client=fake_herdr, zcode=NullZCodeAdapter())
    command = command_of(start_call(fake_herdr, -1))
    assert command[command.index("--model") + 1] == "prov/m2"


def test_cli_requires_arguments(
    paths: Paths, fake_herdr: FakeHerdr, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in (
        ["spawn"],
        ["spawn", "w1"],
        ["spawn", "w1", "worker", "--bogus"],
        ["spawn", "w1", "worker", "--model"],
        ["stop"],
        ["result"],
        ["diff"],
        ["peek"],
        ["note", "w1"],
    ):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, client=fake_herdr, zcode=NullZCodeAdapter())
        assert raised.value.code == 2
        assert capsys.readouterr().out == cli.USAGE


def test_fallback_text_matches_the_stored_shape() -> None:
    entries = [
        FallbackEntry(harness="codex", model="gpt-x", thinking="max"),
        FallbackEntry(harness="pi", model="prov/m1", thinking=""),
    ]
    assert spawn.fallback_text(entries) == (
        '[{"harness":"codex","model":"gpt-x","thinking":"max"},'
        '{"harness":"pi","model":"prov/m1","thinking":""}]'
    )
    assert spawn.fallback_text([]) == "[]"


def test_require_exact_pi_model_matches_provider_and_id() -> None:
    spawn.require_exact_pi_model("prov/m1", PI_CATALOG, "slot worker")
    spawn.require_exact_pi_model("prov/m1:high", PI_CATALOG, "slot worker")
    with pytest.raises(HdError) as raised:
        spawn.require_exact_pi_model("prov/m9", PI_CATALOG, "slot worker")
    message = str(raised.value)
    assert "slot worker: pi has no exact model prov/m9" in message
    assert "exact IDs containing m9:" in message
