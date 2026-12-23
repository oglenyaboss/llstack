from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import hdlib.ask as ask
import hdlib.cli as cli
import hdlib.config as hd_config
import hdlib.env as hd_env
import hdlib.gitops as gitops
import hdlib.inspect as inspect
import hdlib.journal as journal
import hdlib.locks as locks
import hdlib.spawn as spawn
import hdlib.state as state
import hdlib.verify as verify
import pytest
from conftest import FakeTransport
from hdlib.config import FallbackEntry
from hdlib.errors import HdError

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
    for var in ("HD_SESSION", "HC_TERMINAL_ID", "HC_TERMINAL_SOCKET", "HC_SCOPE"):
        monkeypatch.delenv(var, raising=False)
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
        run_dir=cache / "herdr-delegate" / "sessions" / "h1_test_p0",
        run_root=cache / "herdr-delegate",
    )


@pytest.fixture
def fake_transport(paths: Paths) -> FakeTransport:
    paths.session_dir.mkdir(parents=True, exist_ok=True)
    return FakeTransport(paths.session_dir)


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
    transport: FakeTransport,
    name: str = "w1",
    slot: str = "worker",
    *,
    keep_ask_state: bool = False,
) -> str:
    return spawn.cmd_spawn(
        name,
        slot,
        transport=transport,
        keep_ask_state=keep_ask_state,
    )


def start_call(transport: FakeTransport, index: int = -1) -> list[str]:
    launch = transport.launches[index]
    command: list[str] = ["pi", "--mode", "rpc"]
    for extension in launch.extensions:
        command += ["-e", str(extension)]
    session = launch.resume_session
    if session is None and launch.name in transport.workers:
        session_value = transport.workers[launch.name].session_file
        session = Path(session_value) if session_value else None
    if session is not None:
        command += ["--session", str(session)]
    command += ["--model", launch.model]
    if launch.thinking:
        command += ["--thinking", launch.thinking]
    if launch.tools:
        command += ["--tools", ",".join(launch.tools)]
    for prompt in launch.system_prompts:
        command += ["--append-system-prompt", str(prompt)]
    return command


def command_of(call: list[str]) -> list[str]:
    if "--" in call:
        return call[call.index("--") + 1 :]
    return call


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


def test_temp_config_path_detects_tmp_and_tmpdir() -> None:
    assert hd_config.is_temp_config_path(Path("/tmp/example/config.json"))
    assert hd_config.is_temp_config_path(
        Path("/custom-tmp/config.json"), env={"TMPDIR": "/custom-tmp"}
    )
    assert not hd_config.is_temp_config_path(Path("/home/example/.config/hd/config.json"), env={})


def test_temp_config_warning_on_spawn_stderr(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TMPDIR", str(paths.tmp))
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    line = spawn_pi(paths, fake_transport)
    assert line == f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}"
    captured = capsys.readouterr()
    assert f"warning: HD_CONFIG points to temporary path {paths.config}" in captured.err
    assert captured.out == ""


def test_temp_config_runtime_error_does_not_abort_spawn(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("TMPDIR", str(paths.tmp))
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})

    def boom(path: Path, env: object = None) -> bool:
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(hd_config, "is_temp_config_path", boom)
    line = spawn_pi(paths, fake_transport)
    assert line == f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}"


def test_temp_config_broken_pipe_does_not_abort_spawn(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TMPDIR", str(paths.tmp))
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})

    class BrokenStderr:
        def write(self, text: str) -> int:
            raise BrokenPipeError("closed")

        def flush(self) -> None:
            raise BrokenPipeError("closed")

    monkeypatch.setattr(sys, "stderr", BrokenStderr())
    line = spawn_pi(paths, fake_transport)
    assert line == f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}"


def test_temp_config_closed_pipe_stderr_exits_zero_not_120(
    paths: Paths, fake_pi: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TMPDIR", str(paths.tmp))
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    paths.session_dir.mkdir(parents=True, exist_ok=True)
    tests_dir = Path(__file__).resolve().parent
    skill_dir = tests_dir.parent
    code = (
        "from pathlib import Path\n"
        "import sys\n"
        f"sys.path.insert(0, {str(tests_dir)!r})\n"
        f"sys.path.insert(0, {str(skill_dir)!r})\n"
        "from conftest import FakeTransport\n"
        "import hdlib.cli as cli\n"
        f"transport = FakeTransport(Path({str(paths.session_dir)!r}))\n"
        "cli.main(['spawn', 'w1', 'worker'], transport=transport)\n"
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(skill_dir), str(tests_dir), env.get("PYTHONPATH", "")) if part
    )
    read_fd, write_fd = os.pipe()
    completed: subprocess.CompletedProcess[str] | None = None
    try:
        os.close(read_fd)
        read_fd = -1
        completed = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(paths.repo),
            env=env,
            stdout=subprocess.PIPE,
            stderr=write_fd,
            text=True,
            timeout=60,
        )
    finally:
        if read_fd >= 0:
            os.close(read_fd)
        os.close(write_fd)
    assert completed is not None
    assert completed.returncode == 0
    assert completed.stdout.startswith("spawned w1")


def test_temp_config_no_warning_when_hd_config_unset(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    default_config = Path(os.environ["XDG_CONFIG_HOME"]) / "hd" / "config.json"
    default_config.parent.mkdir(parents=True, exist_ok=True)
    default_config.write_text(
        json.dumps({"default": {"harness": "pi", "model": "prov/m1"}}), encoding="utf-8"
    )
    monkeypatch.delenv("HD_CONFIG")
    line = spawn_pi(paths, fake_transport)
    assert line.startswith("spawned w1")
    captured = capsys.readouterr()
    assert "temporary path" not in captured.err


def test_temp_config_no_warning_for_non_temp_path(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    monkeypatch.setattr(hd_config, "is_temp_config_path", lambda path, env=None: False)
    line = spawn_pi(paths, fake_transport)
    assert line.startswith("spawned w1")
    captured = capsys.readouterr()
    assert "temporary path" not in captured.err


def test_cmd_spawn_pi_records_state_and_starts_agent(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    line = spawn_pi(paths, fake_transport)
    assert line == f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}"
    assert state.read_role("w1") == "worker"
    assert state.read_slot("w1") == "worker"
    assert state.read_kind("w1") == "pi"
    assert state.read_model("w1") == "prov/m1"
    assert state.read_cwd("w1") == str(paths.repo)
    assert state.read("w1", "fallback") == "[]"
    assert not (paths.run_dir / "tab-w1").exists()
    launch = fake_transport.launches[-1]
    assert launch.name == "w1"
    assert launch.cwd == paths.repo
    assert launch.progress_sink.kind == "sheprd"
    assert launch.progress_sink.run_root == str(paths.run_root)
    assert launch.progress_target is not None
    assert launch.progress_target.env_var == "HERDR_WORKSPACE_ID"
    start = start_call(fake_transport)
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
    assert launch.system_prompts[-1] == SKILL_DIR / "roles" / "_envelope.md"


def test_cmd_spawn_pi_passes_thinking_and_session(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1", "thinking": "low"}})
    rollout = paths.tmp / "rollout.jsonl"
    rollout.write_text("", encoding="utf-8")
    spawn.cmd_spawn("w1", "worker", transport=fake_transport, session=str(rollout))
    command = command_of(start_call(fake_transport))
    assert command[command.index("--thinking") + 1] == "low"
    assert command[command.index("--session") + 1] == str(rollout)


def test_cmd_spawn_pi_passes_extensions_to_pi_and_the_catalog(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path, monkeypatch: pytest.MonkeyPatch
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
    spawn_pi(paths, fake_transport)
    command = command_of(start_call(fake_transport))
    extensions = [command[index + 1] for index, value in enumerate(command) if value == "-e"]
    assert extensions == [
        "builtin:mcp",
        "builtin:tool-search",
        "builtin:codemode",
        "/x/a.ts",
        str(paths.home / "b.ts"),
    ]
    catalog = (paths.tmp / "pi.calls").read_text(encoding="utf-8")
    assert "--list-models" in catalog
    assert str(state_file) not in catalog
    assert "/x/a.ts" in catalog


def test_cmd_spawn_rejects_a_non_exact_pi_model(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m9"}})
    with pytest.raises(HdError) as raised:
        spawn_pi(paths, fake_transport)
    assert "pi has no exact model prov/m9" in str(raised.value)
    assert fake_transport.calls == []


def test_cmd_spawn_rejects_an_unknown_slot(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    with pytest.raises(HdError) as raised:
        spawn_pi(paths, fake_transport, slot="ghost")
    assert str(raised.value) == f"unknown slot ghost in {paths.config}"
    assert fake_transport.calls == []


def test_cmd_spawn_fresh_resets_brief_validation_and_closes_the_ask(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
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
    spawn_pi(paths, fake_transport)
    assert not state.brief_validated("w1")
    assert state.read_ask_end("w1") is not None
    assert state.read_out("w1") == "docs/out.md"
    assert state.read_base("w1") == "abc"
    assert state.read_scope("w1") == ["src/a"]
    assert state.read_check("w1") == "just check"
    assert state.read_head("w1") == "deadbeef"


def test_cmd_spawn_keep_ask_state_preserves_every_marker(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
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
    spawn_pi(paths, fake_transport, keep_ask_state=True)
    assert state.brief_validated("w1")
    assert not state.exists("w1", "ask-end")
    assert state.read_out("w1") == "docs/out.md"
    assert state.read_base("w1") == "abc"
    assert state.read_scope("w1") == ["src/a"]
    assert state.read_check("w1") == "just check"
    assert state.read_head("w1") == "deadbeef"


def test_cmd_stop_saves_session_closes_pane_and_ends_the_ask(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    state.write_ask_start("w1", 1000)
    state.write_mark("w1", "session", 3)
    session_before = state.read_session("w1")
    line = spawn.cmd_stop("w1", transport=fake_transport)
    assert line == "stopped w1; bring back with: hd resume w1"
    assert state.read_session("w1") == session_before
    assert fake_transport.stops == ["w1"]
    assert fake_transport.probe(paths.run_dir, "w1") == "dead"
    assert not state.exists("w1", "mark")
    assert state.read_ask_end("w1") is not None


def test_cmd_stop_leaves_ask_end_alone_without_an_open_ask(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    state.remove("w1", "ask-start")
    spawn.cmd_stop("w1", transport=fake_transport)
    assert not state.exists("w1", "ask-end")
    spawn_pi(paths, fake_transport, name="w2")
    state.write_ask_start("w2", 10)
    state.write_ask_end("w2", 5)
    spawn.cmd_stop("w2", transport=fake_transport)
    assert state.read_ask_end("w2") == 5


def test_stop_journals_open_ask_and_skips_closed_ask(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    submitted = int(time.time()) - 5
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    spawn.cmd_stop("w1", transport=fake_transport)
    target = paths.run_root / "journal.jsonl"
    events = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    asks = [event for event in events if event.get("event") == "ask" and event.get("name") == "w1"]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: stopped"
    assert asks[0]["submit_ts"] == submitted
    assert asks[0]["reply_ts"] is not None
    assert isinstance(asks[0]["model_s"], int) and asks[0]["model_s"] >= 0
    spawn_pi(paths, fake_transport, name="w2")
    state.write_ask_start("w2", submitted)
    state.write_ask_end("w2", submitted + 1)
    spawn.cmd_stop("w2", transport=fake_transport)
    after = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    assert len(after) == len(events)


def test_stop_before_submit_journals_zero_model_s(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    state.write_ask_start("w1", 1000)
    spawn.cmd_stop("w1", transport=fake_transport)
    target = paths.run_root / "journal.jsonl"
    events = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    asks = [event for event in events if event.get("event") == "ask" and event.get("name") == "w1"]
    assert len(asks) == 1
    assert asks[0]["status"] == "STATUS: stopped"
    assert asks[0]["model_s"] == 0
    assert isinstance(asks[0]["reply_ts"], int)


def test_cmd_stop_keeps_state_when_transport_stop_fails(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    state.write_ask_start("w1", 1000)
    state.write_mark("w1", "session", 3)
    session_before = state.read_session("w1")
    fake_transport.stop_error = HdError("cannot confirm holder for w1 is dead")
    with pytest.raises(HdError) as raised:
        spawn.cmd_stop("w1", transport=fake_transport)
    assert "cannot confirm holder" in str(raised.value)
    assert state.exists("w1", "mark")
    assert not state.exists("w1", "ask-end")
    assert state.read_session("w1") == session_before
    assert fake_transport.stops == []


def test_cmd_resume_restores_saved_flags_and_the_raw_fallback(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1", "thinking": "low"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    session = state.read_session("w1")
    other = paths.tmp / "other"
    other.mkdir()
    state.write_cwd("w1", str(other))
    state.write_model("w1", "prov/m2")
    state.write("w1", "thinking", "")
    saved_fallback = '[{"harness":"pi","model":"prov/m9","thinking":"max"}]'
    state.write_raw("w1", "fallback", saved_fallback)
    fake_transport.calls.clear()
    line = spawn.cmd_resume("w1", transport=fake_transport)
    assert line == f"spawned w1 role=worker model=prov/m2 cwd={other}"
    command = command_of(start_call(fake_transport))
    assert command[command.index("--session") + 1] == session
    assert command[command.index("--model") + 1] == "prov/m2"
    assert "--thinking" not in command
    assert fake_transport.launches[-1].cwd == other
    assert state.read("w1", "fallback") == saved_fallback
    assert state.read_cwd("w1") == str(other)


def test_cmd_resume_falls_back_to_the_saved_role_for_a_gone_slot(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(
        paths,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"custom": {"role": "worker", "model": "prov/m2"}},
        },
    )
    spawn_pi(paths, fake_transport, slot="custom")
    spawn.cmd_stop("w1", transport=fake_transport)
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    line = spawn.cmd_resume("w1", transport=fake_transport)
    assert line == f"spawned w1 role=worker model=prov/m2 cwd={paths.repo}"
    assert state.read_slot("w1") == "worker"


def test_cmd_resume_restores_the_saved_thinking(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1", "thinking": "high"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    spawn.cmd_resume("w1", transport=fake_transport)
    command = command_of(start_call(fake_transport, -1))
    assert command[command.index("--thinking") + 1] == "high"


def test_cmd_resume_restores_the_saved_agent_over_the_config(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    write_config(paths, {"default": {"harness": "codex", "model": "gpt-x"}})
    spawn.cmd_resume("w1", transport=fake_transport)
    start = start_call(fake_transport, -1)
    assert state.read_kind("w1") == "pi"
    assert command_of(start)[command_of(start).index("--model") + 1] == "prov/m1"


def test_cmd_resume_requires_an_existing_session_file(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    state.write_session("w1", str(paths.tmp / "missing.jsonl"))
    with pytest.raises(HdError) as raised:
        spawn.cmd_resume("w1", transport=fake_transport)
    assert str(raised.value) == "no stopped session for w1"


def test_cmd_resume_pi_validates_cwd_against_session_header(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    session = Path(state.read_session("w1"))
    orig = paths.repo
    other = paths.tmp / "other"
    other.mkdir()
    session.write_text(json.dumps({"type": "session", "cwd": str(orig)}) + "\n", encoding="utf-8")
    state.write_cwd("w1", str(other))
    with pytest.raises(HdError) as raised:
        spawn.cmd_resume("w1", transport=fake_transport, cwd=str(other))
    assert str(orig) in str(raised.value)
    spawn.cmd_resume("w1", transport=fake_transport, cwd=str(orig))
    assert state.read_cwd("w1") == str(orig.resolve())


def test_cmd_resume_pi_symlink_alias_persists_canonical_pinned_cwd(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    session = Path(state.read_session("w1"))
    session.write_text(
        json.dumps({"type": "session", "cwd": str(paths.repo)}) + "\n", encoding="utf-8"
    )
    subdir = paths.repo / "subdir"
    subdir.mkdir()
    other = paths.tmp / "other"
    other.mkdir()
    (other / "link").symlink_to(subdir, target_is_directory=True)
    spawn.cmd_resume("w1", transport=fake_transport, cwd=str(other / "link" / ".."))
    assert state.read_cwd("w1") == str(paths.repo.resolve())
    assert state.read_cwd("w1") != str(other)


def test_cmd_ls_reports_each_live_agent(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(
        paths,
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"review-a": {"role": "scout", "model": "prov/m2"}},
        },
    )
    spawn_pi(paths, fake_transport)
    spawn_pi(paths, fake_transport, name="r1", slot="review-a")
    session = Path(state.read_session("w1"))
    write_reply(session, "hi")
    fake_transport.set_state("w1", "working")
    assert inspect.cmd_ls(transport=fake_transport) == (
        "r1 scout slot=review-a idle ctx= model=prov/m2\nw1 worker working ctx=5k model=prov/m1"
    )
    fake_transport.stop(paths.run_dir, "r1")
    assert inspect.cmd_ls(transport=fake_transport) == ("w1 worker working ctx=5k model=prov/m1")


def test_cmd_diff_prints_the_tree_diff_against_the_snapshot(
    paths: Paths, fake_transport: FakeTransport
) -> None:
    state.write_base("w1", gitops.snapshot_tree(str(paths.repo)))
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


def test_cmd_peek_reads_recent_lines(paths: Paths, fake_transport: FakeTransport) -> None:
    fake_transport.peek_texts["w1"] = "one\ntwo\nthree\n"
    assert inspect.cmd_peek("w1", 2, transport=fake_transport) == "two\nthree"
    assert inspect.cmd_peek("w1", 5, transport=fake_transport) == "one\ntwo\nthree"


def test_screen_tail_uses_transport_peek(paths: Paths, fake_transport: FakeTransport) -> None:
    fake_transport.peek_texts["w1"] = "LIVE\n"
    assert inspect.screen_tail("w1", transport=fake_transport) == "LIVE"


def test_cmd_peek_raises_for_unknown_worker(paths: Paths, fake_transport: FakeTransport) -> None:
    with pytest.raises(HdError, match="no agent w1"):
        inspect.cmd_peek("w1", 5, transport=fake_transport)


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
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    session = Path(state.read_session("w1"))
    write_reply(session, "done")
    assert inspect.print_result("w1", transport=fake_transport) == ("done\nctx=5k")


def test_print_result_marks_unsettled_ask(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    session = Path(state.read_session("w1"))
    write_reply(session, "done")
    state.write_ask_start("w1", 100)
    unsettled = inspect.print_result("w1", transport=fake_transport)
    assert unsettled.endswith("[unsettled — run hd wait w1]")
    state.write_ask_end("w1", 101)
    settled = inspect.print_result("w1", transport=fake_transport)
    assert "[unsettled" not in settled
    assert settled == "done\nctx=5k"


def test_print_result_skips_entries_before_the_mark(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    session = Path(state.read_session("w1"))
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
    assert inspect.print_result("w1", transport=fake_transport) == ("new\nctx=2k")


def test_print_result_falls_back_to_the_screen_tail(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    fake_transport.peek_texts["w1"] = "SCREEN\n"
    assert inspect.print_result("w1", transport=fake_transport) == (
        "STATUS: no_reply\n--- screen tail:\nSCREEN"
    )


def test_print_result_no_reply_marks_unsettled_ask(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    state.write_ask_start("w1", 100)
    result = inspect.print_result("w1", transport=fake_transport)
    assert "STATUS: no_reply" in result
    assert result.endswith("[unsettled — run hd wait w1]")


def test_print_result_without_a_session_file_falls_back_to_screen_tail(
    paths: Paths, fake_transport: FakeTransport
) -> None:
    paths.run_dir.mkdir(parents=True)
    fake_transport.peek_texts["w1"] = "SCREEN\n"
    assert inspect.print_result("w1", transport=fake_transport) == (
        "STATUS: no_reply\n--- screen tail:\nSCREEN"
    )


def test_print_result_respects_a_legacy_one_line_mark(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    session = Path(state.read_session("w1"))
    write_reply(session, "stale")
    (paths.run_dir / "w1.mark").write_text(f"{session} 1\n", encoding="utf-8")
    fake_transport.peek_texts["w1"] = "SCREEN\n"
    assert inspect.print_result("w1", transport=fake_transport) == (
        "STATUS: no_reply\n--- screen tail:\nSCREEN"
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
    result = inspect.print_result("w1", transport=fake_transport)
    assert "fresh" in result
    assert "stale" not in result
    assert result.endswith("ctx=3k")


def test_cli_usage_without_a_command(
    paths: Paths, fake_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    for argv in ([], ["bogus"]):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, transport=fake_transport)
        assert raised.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == cli.USAGE
        assert captured.err == ""
    lines = cli.USAGE.splitlines()
    assert lines[0] == (
        "hd spawn <name> <slot> [--agent pi] [--cwd DIR | --wt NAME]"
        " [--model M] [--thinking T] [--session FILE] [--epic N] [--issue N]"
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


def test_cmd_ask_counts_only_lf_bytes_for_session_mark(
    paths: Paths, fake_transport: FakeTransport
) -> None:
    paths.run_dir.mkdir(parents=True)
    session = paths.session_dir / "w1.jsonl"
    write_reply(session, "stale")
    session.write_bytes(session.read_bytes().rstrip(b"\n") + b"\r\n\r")
    fake_transport.add_worker("w1", session_file=str(session))
    assert ask.cmd_ask(["w1", "test prompt", "--no-wait"], fake_transport) == ("asked w1")
    assert state.read_mark("w1") == (str(session), 1)


def test_settle_ask_sends_utf8_autofix_for_raw_outside_path(
    paths: Paths, fake_transport: FakeTransport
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
    fake_transport.add_worker("w1", session_file=str(session))
    fake_transport.queue_result("w1", text="STATUS: done")

    assert ask.settle_ask("w1", 1000, transport=fake_transport).settled
    [(prompt_name, prompt)] = fake_transport.prompts
    assert prompt_name == "w1"
    assert "Files changed outside Scope:" in prompt
    assert "caf�.md." in prompt
    assert (paths.run_dir / "w1.outside").read_bytes() == b"caf\xe9.md\n"


def test_cli_dispatches_spawn_stop_resume_and_ls(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    cli.main(["spawn", "w1", "worker"], transport=fake_transport)
    assert capsys.readouterr().out == (f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}\n")
    cli.main(["ls"], transport=fake_transport)
    assert capsys.readouterr().out == "w1 worker idle ctx= model=prov/m1\n"
    cli.main(["stop", "w1"], transport=fake_transport)
    assert capsys.readouterr().out == "stopped w1; bring back with: hd resume w1\n"
    cli.main(["resume", "w1"], transport=fake_transport)
    assert capsys.readouterr().out == (f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}\n")


def test_cli_dispatches_result_diff_peek_and_note(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    session = Path(state.read_session("w1"))
    write_reply(session, "hello")
    cli.main(["result", "w1"], transport=fake_transport)
    assert capsys.readouterr().out == "hello\nctx=5k\n"
    fake_transport.peek_texts["w1"] = "peek body\n"
    cli.main(["peek", "w1", "7"], transport=fake_transport)
    assert capsys.readouterr().out == "peek body\n"
    state.write_base("w1", gitops.snapshot_tree(str(paths.repo)))
    (paths.repo / "tracked.txt").write_text("changed\n", encoding="utf-8")
    cli.main(["diff", "w1", "--name-only"], transport=fake_transport)
    assert capsys.readouterr().out == "tracked.txt\n"
    cli.main(["note", "w1", "root cause"], transport=fake_transport)
    assert capsys.readouterr().out == f"noted in {paths.run_root / 'journal.jsonl'}\n"


def test_cli_dispatches_friction_without_spawning_an_agent(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(
        ["friction", "brief gate rejected Removes"],
        transport=fake_transport,
    )
    assert capsys.readouterr().out == (f"recorded friction in {paths.run_root / 'journal.jsonl'}\n")
    assert fake_transport.prompts == []
    assert not list(paths.run_dir.glob("*.role"))
    raw = (paths.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(raw)["text"] == "brief gate rejected Removes"


def test_cli_friction_requires_one_non_blank_text_argument(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (["friction"], ["friction", "   "], ["friction", "a", "b"]):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, transport=fake_transport)
        assert raised.value.code == 2
        assert capsys.readouterr().out == cli.USAGE
        assert "hd friction <text>" in cli.USAGE
    assert not (paths.run_root / "journal.jsonl").exists()


@contextlib.contextmanager
def _held_journal_lock(run_root: Path) -> Iterator[None]:
    run_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(run_root / ".journal.flock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _setup_worker(paths: Paths, transport: FakeTransport, name: str = "w1") -> Path:
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    state.write_role(name, "worker")
    state.write_slot(name, "worker")
    state.write_kind(name, "pi")
    state.write_model(name, "prov/m1")
    state.write_cwd(name, str(paths.repo))
    session = paths.session_dir / f"{name}.jsonl"
    transport.add_worker(name, session_file=str(session))
    return session


def test_cli_note_and_friction_strict_parsing(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bad_argv = [
        ["note", "", "x"],
        ["note", "w1", "   "],
        ["note", "w1", "a", "b"],
        ["friction", "--bad", "x"],
        ["friction", "--kind", "a", "--kind", "b", "x"],
        ["friction", "--kind", "   ", "x"],
        ["friction", "a", "b"],
    ]
    for argv in bad_argv:
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, transport=fake_transport)
        assert raised.value.code == 2
        captured = capsys.readouterr()
        assert captured.out == cli.USAGE
        assert "hd friction <text>" in captured.out
        assert captured.err == ""
    assert not (paths.run_root / "journal.jsonl").exists()


def test_cli_friction_rejects_short_flags_before_double_dash(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for argv in (["friction", "-x"], ["friction", "-h"]):
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, transport=fake_transport)
        assert raised.value.code == 2
        assert capsys.readouterr().out == cli.USAGE
    assert not (paths.run_root / "journal.jsonl").exists()
    cli.main(["friction", "--", "-x"], transport=fake_transport)
    assert capsys.readouterr().out == f"recorded friction in {paths.run_root / 'journal.jsonl'}\n"
    raw = (paths.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert json.loads(raw)["text"] == "-x"


def test_cli_friction_flags_and_double_dash(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cli.main(["friction", "--kind", "gate", "--agent", "w1", "msg"], transport=fake_transport)
    cli.main(["friction", "msg", "--kind", "gate"], transport=fake_transport)
    cli.main(["friction", "--", "--slow"], transport=fake_transport)
    captured = capsys.readouterr()
    assert captured.out.count("recorded friction in") == 3
    entries = [
        json.loads(line)
        for line in (paths.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert entries[0]["text"] == "msg"
    assert entries[0]["name"] == "w1"
    assert entries[0]["kind"] == "gate"
    assert entries[1]["text"] == "msg"
    assert "name" not in entries[1]
    assert entries[1]["kind"] == "gate"
    assert entries[2]["text"] == "--slow"
    assert "name" not in entries[2]
    assert "kind" not in entries[2]


def test_note_and_friction_raise_hderr_when_journal_is_a_directory(paths: Paths) -> None:
    (paths.run_root / "journal.jsonl").mkdir(parents=True)
    with pytest.raises(HdError, match="failed to append friction to journal"):
        inspect.cmd_friction("x")
    with pytest.raises(HdError, match="failed to append note to journal"):
        inspect.cmd_note("w1", "x")
    with pytest.raises(OSError):
        journal.journal_rejected(
            "w1", "worker_brief", ["bad"], run_dir=paths.run_dir, run_root=paths.run_root
        )


def test_stop_completes_under_held_journal_lock(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    state.write_ask_start("w1", int(time.time()) - 5)
    monkeypatch.setattr(locks, "JOURNAL_TIMEOUT_S", 0.2)
    with _held_journal_lock(paths.run_root):
        line = spawn.cmd_stop("w1", transport=fake_transport)
    assert line.startswith("stopped w1")
    assert state.exists("w1", "ask-end")
    assert "hd: warning: failed to append ask to journal:" in capsys.readouterr().err
    spawn.cmd_stop("w1", transport=fake_transport)
    target = paths.run_root / "journal.jsonl"
    entries = (
        [json.loads(item) for item in target.read_text(encoding="utf-8").splitlines()]
        if target.is_file()
        else []
    )
    assert [e for e in entries if e.get("status") == "STATUS: stopped"] == []


def test_finish_completes_under_held_journal_lock(
    paths: Paths,
    fake_transport: FakeTransport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worker(paths, fake_transport)
    assert ask.cmd_ask(["w1", "Q", "--no-wait"], fake_transport) == "asked w1"
    monkeypatch.setattr(locks, "JOURNAL_TIMEOUT_S", 0.2)
    with _held_journal_lock(paths.run_root):
        result = ask.finish("w1", 600000, transport=fake_transport)
    assert "STATUS: done" in result
    assert state.exists("w1", "ask-end")
    assert "hd: warning: failed to append ask to journal:" in capsys.readouterr().err


def test_finish_respects_deadline_under_held_journal_lock(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worker(paths, fake_transport)
    assert ask.cmd_ask(["w1", "Q", "--no-wait"], fake_transport) == "asked w1"
    capsys.readouterr()
    with _held_journal_lock(paths.run_root):
        started = time.monotonic()
        result = ask.finish("w1", 600000, transport=fake_transport, deadline=time.monotonic() + 1.5)
        elapsed = time.monotonic() - started
    assert elapsed < 4.0
    assert "STATUS: done" in result
    assert state.exists("w1", "ask-end")
    assert "hd: warning: failed to append ask to journal:" in capsys.readouterr().err


def test_finish_cancelled_under_held_journal_lock_never_journals(
    paths: Paths,
    fake_transport: FakeTransport,
) -> None:
    _setup_worker(paths, fake_transport)
    assert ask.cmd_ask(["w1", "Q", "--no-wait"], fake_transport) == "asked w1"
    paths.run_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(paths.run_root / ".journal.flock", os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)

    def handler(signum: int, frame: Any) -> None:
        verify.note_cancellation(signum)

    verify.begin_cancellation()
    previous = signal.signal(signal.SIGINT, handler)

    def release_after_signal() -> None:
        time.sleep(0.25)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.25)
        fcntl.flock(fd, fcntl.LOCK_UN)

    releaser = threading.Thread(target=release_after_signal)
    releaser.start()
    try:
        with pytest.raises(SystemExit) as raised:
            ask.finish("w1", 600000, transport=fake_transport)
    finally:
        signal.signal(signal.SIGINT, previous)
        verify.end_cancellation()
        releaser.join(timeout=5)
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert raised.value.code == 130
    target = paths.run_root / "journal.jsonl"
    entries = (
        [json.loads(item) for item in target.read_text(encoding="utf-8").splitlines()]
        if target.is_file()
        else []
    )
    assert [entry.get("status") for entry in entries] == []
    assert not state.exists("w1", "ask-end")
    spawn.cmd_stop("w1", transport=fake_transport)
    statuses = [
        json.loads(item).get("status") for item in target.read_text(encoding="utf-8").splitlines()
    ]
    assert statuses == ["STATUS: stopped"]


def test_dispatch_pending_failure_completes_under_held_journal_lock(
    paths: Paths,
    fake_transport: FakeTransport,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _setup_worker(paths, fake_transport)
    submitted = int(time.time()) - 10
    state.write_ask_start("w1", submitted)
    state.write_submit_ts("w1", submitted)
    state.write_turn_start("w1", submitted)
    state.write_reply_ts("w1", submitted + 5)
    state.write_model_s("w1", 5)
    state.write_turn_id("w1", 1)
    state.write_pending(
        "w1",
        "autofix",
        "fix it",
        {"rounds": 1, "reasons": ["check"], "output": "--- autofix 1/2: check", "old_turn_id": 1},
    )
    fake_transport.set_probe("w1", "dead")
    monkeypatch.setattr(locks, "JOURNAL_TIMEOUT_S", 0.2)
    with _held_journal_lock(paths.run_root), pytest.raises(HdError):
        ask.dispatch_pending_prompt("w1", transport=fake_transport, deadline=time.monotonic() + 5)
    assert state.read_pending("w1") is None
    assert state.exists("w1", "ask-end")
    assert "hd: warning: failed to append ask to journal:" in capsys.readouterr().err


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
    fake_transport: FakeTransport,
    capsysbinary: pytest.CaptureFixture[bytes],
    args: list[str],
    content: bytes,
    status: int,
    expected: bytes,
) -> None:
    state.write_base("w1", gitops.snapshot_tree(paths.repo))
    (paths.repo / "tracked.txt").write_bytes(content)
    argv = ["diff", "w1", *args]
    if status:
        with pytest.raises(SystemExit) as raised:
            cli.main(argv, transport=fake_transport)
        assert raised.value.code == status
    else:
        cli.main(argv, transport=fake_transport)
    captured = capsysbinary.readouterr()
    assert captured.err == b""
    if "-z" in args:
        assert captured.out == expected
    else:
        assert expected in captured.out
        if "--check" not in args:
            assert b"-original\n" in captured.out


def test_cli_diff_forwards_git_stderr_and_fatal_status(
    paths: Paths, fake_transport: FakeTransport, capsysbinary: pytest.CaptureFixture[bytes]
) -> None:
    missing = "missing-diff-base"
    state.write_base("w1", missing)
    direct = subprocess.run(
        ["git", "diff", missing, gitops.snapshot_tree(paths.repo)], capture_output=True
    )
    assert direct.returncode == 128
    assert b"ambiguous argument 'missing-diff-base'" in direct.stderr
    with pytest.raises(SystemExit) as raised:
        cli.main(["diff", "w1"], transport=fake_transport)
    assert raised.value.code == 128
    captured = capsysbinary.readouterr()
    assert captured.err == direct.stderr
    assert captured.out == b""


def test_cli_passes_ask_and_wait_arguments_to_the_handlers(
    paths: Paths, fake_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    received: list[list[str]] = []

    def handler(arguments: Sequence[str], client: Any) -> str:
        received.append(list(arguments))
        return f"handled {arguments[0]}"

    cli.main(
        ["ask", "w1", "brief", "--timeout", "5"],
        transport=fake_transport,
        ask=handler,
    )
    assert capsys.readouterr().out == "handled w1\n"
    cli.main(
        ["wait", "w1", "w2", "--timeout", "5"],
        transport=fake_transport,
        wait=handler,
    )
    assert capsys.readouterr().out == "handled w1\n"
    assert received == [["w1", "brief", "--timeout", "5"], ["w1", "w2", "--timeout", "5"]]


def test_cli_default_ask_and_wait_dispatch(
    paths: Paths,
    fake_transport: FakeTransport,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hdlib.ask as ask_module
    import hdlib.wait as wait_module

    received: list[tuple[str, list[str]]] = []

    def fake_ask(arguments: Sequence[str], client: Any) -> str:
        received.append(("ask", list(arguments)))
        return "asked"

    def fake_wait(arguments: Sequence[str], client: Any) -> str:
        received.append(("wait", list(arguments)))
        return "waited"

    monkeypatch.setattr(ask_module, "cmd_ask", fake_ask)
    monkeypatch.setattr(wait_module, "cmd_wait", fake_wait)
    cli.main(["ask", "w1", "hi", "--no-wait"], transport=fake_transport)
    cli.main(["wait", "w1"], transport=fake_transport)
    assert received == [
        ("ask", ["w1", "hi", "--no-wait"]),
        ("wait", ["w1"]),
    ]
    assert capsys.readouterr().out == "asked\nwaited\n"


def test_cli_reports_hd_errors_on_stderr(
    paths: Paths, fake_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as raised:
        cli.main(["stop", "w1"], transport=fake_transport)
    assert raised.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "hd: no worker w1\n"


def test_cli_passes_spawn_flags_through(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    cli.main(
        [
            "spawn",
            "w1",
            "worker",
            "--agent",
            "pi",
            "--model",
            "prov/m1",
            "--thinking",
            "max",
            "--cwd",
            str(paths.repo),
        ],
        transport=fake_transport,
    )
    assert capsys.readouterr().out.startswith(
        f"spawned w1 role=worker model=prov/m1 cwd={paths.repo}"
    )
    command = command_of(start_call(fake_transport))
    assert command[command.index("--thinking") + 1] == "max"


def test_cli_passes_resume_flags_through(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    capsys.readouterr()
    cli.main(["resume", "w1", "--model", "prov/m2"], transport=fake_transport)
    command = command_of(start_call(fake_transport, -1))
    assert command[command.index("--model") + 1] == "prov/m2"


def test_cli_requires_arguments(
    paths: Paths, fake_transport: FakeTransport, capsys: pytest.CaptureFixture[str]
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
            cli.main(argv, transport=fake_transport)
        assert raised.value.code == 2
        assert capsys.readouterr().out == cli.USAGE


def test_fallback_text_matches_the_stored_shape() -> None:
    entries = [
        FallbackEntry(harness="pi", model="prov/m9", thinking="max"),
        FallbackEntry(harness="pi", model="prov/m1", thinking=""),
    ]
    assert spawn.fallback_text(entries) == (
        '[{"harness":"pi","model":"prov/m9","thinking":"max"},'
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


def test_cmd_resume_already_running_never_stops_existing_worker(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    role_before = (paths.run_dir / "w1.role").read_bytes()
    session_before = (paths.run_dir / "w1.session").read_bytes()
    stops_before = list(fake_transport.stops)
    with pytest.raises(HdError, match="already running"):
        spawn.cmd_resume("w1", transport=fake_transport)
    assert fake_transport.stops == stops_before
    assert fake_transport.probe(paths.run_dir, "w1") == "alive"
    assert (paths.run_dir / "w1.role").read_bytes() == role_before
    assert (paths.run_dir / "w1.session").read_bytes() == session_before


def test_cmd_resume_missing_session_never_stops_anyone(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    stops_before = list(fake_transport.stops)
    state.write_session("w1", str(paths.tmp / "missing.jsonl"))
    with pytest.raises(HdError, match="no stopped session"):
        spawn.cmd_resume("w1", transport=fake_transport)
    assert fake_transport.stops == stops_before


def test_cmd_spawn_unknown_probe_refuses_without_mutating_state(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    other = paths.tmp / "other"
    other.mkdir()
    state.write_cwd("w1", str(other))
    state.write_role("w1", "worker")
    state.write_session("w1", str(other / "sess.jsonl"))
    state.write_turn_id("w1", 7)
    fake_transport.set_probe("w1", "unknown")
    with pytest.raises(HdError, match="cannot verify"):
        spawn.cmd_spawn("w1", "worker", transport=fake_transport, cwd=str(paths.repo))
    assert state.read_cwd("w1") == str(other)
    assert state.read_session("w1") == str(other / "sess.jsonl")
    assert state.read_turn_id("w1") == 7
    assert fake_transport.launches == []


def test_cmd_spawn_transport_rejection_leaves_prior_state_intact(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    paths.run_dir.mkdir(parents=True, exist_ok=True)
    other = paths.tmp / "other"
    other.mkdir()
    state.write_cwd("w1", str(other))
    state.write_role("w1", "worker")
    state.write_session("w1", str(other / "sess.jsonl"))
    fake_transport.spawn_error = HdError("corrupt metadata for w1")
    with pytest.raises(HdError, match="corrupt metadata"):
        spawn.cmd_spawn("w1", "worker", transport=fake_transport, cwd=str(paths.repo))
    assert state.read_cwd("w1") == str(other)
    assert state.read_role("w1") == "worker"
    assert state.read_session("w1") == str(other / "sess.jsonl")


def test_cmd_resume_loser_does_not_stop_concurrent_winner(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn_pi(paths, fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    loser_session = state.read_session("w1")
    stops_before = list(fake_transport.stops)

    winner_session = paths.tmp / "winner-session.jsonl"
    winner_session.write_text("", encoding="utf-8")
    winner_launch = replace(fake_transport.launches[0], resume_session=winner_session)
    original_spawn = fake_transport.spawn

    def winning_spawn(launch: Any) -> Any:
        # A concurrent caller launches generation 2 first; our spawn then loses.
        original_spawn(winner_launch)
        state.write_session("w1", str(winner_session))
        state.write_cwd("w1", str(paths.repo))
        raise HdError("worker w1 is already running")

    monkeypatch_spawn = winning_spawn
    fake_transport.spawn = monkeypatch_spawn  # type: ignore[method-assign]
    with pytest.raises(HdError, match="already running"):
        spawn.cmd_resume("w1", transport=fake_transport)
    assert fake_transport.stops == stops_before
    assert fake_transport.probe(paths.run_dir, "w1") == "alive"
    assert state.read_session("w1") == str(winner_session)
    assert state.read_session("w1") != loser_session


def test_cli_usage_epic_and_issue_flags(paths: Paths) -> None:
    assert cli.USAGE.splitlines()[0] == (
        "hd spawn <name> <slot> [--agent pi] [--cwd DIR | --wt NAME]"
        " [--model M] [--thinking T] [--session FILE] [--epic N] [--issue N]"
    )


def test_cli_spawn_writes_epic_and_issue_sidecars(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    cli.main(
        ["spawn", "w1", "worker", "--epic", "#040", "--issue", "042"],
        transport=fake_transport,
    )
    assert state.read_epic("w1") == "40"
    assert state.read_issue("w1") == "42"
    assert (paths.run_dir / "w1.epic").read_text(encoding="utf-8") == "40\n"
    assert (paths.run_dir / "w1.issue").read_text(encoding="utf-8") == "42\n"


@pytest.mark.parametrize(
    ("label", "value"),
    [
        ("epic", ""),
        ("epic", "0"),
        ("epic", "#0"),
        ("epic", "-5"),
        ("epic", "abc"),
        ("epic", "#40a"),
        ("issue", ""),
        ("issue", "0"),
        ("issue", "#0"),
        ("issue", "-5"),
        ("issue", "abc"),
        ("issue", "#40a"),
    ],
)
def test_spawn_rejects_invalid_epic_and_issue_before_launch(
    paths: Paths, fake_transport: FakeTransport, label: str, value: str
) -> None:
    with pytest.raises(HdError, match=f"invalid --{label}"):
        if label == "epic":
            spawn.cmd_spawn("w1", "worker", transport=fake_transport, epic=value)
        else:
            spawn.cmd_spawn("w1", "worker", transport=fake_transport, issue=value)
    assert fake_transport.launches == []
    assert not state.exists("w1", "epic")
    assert not state.exists("w1", "issue")


def test_cmd_spawn_fresh_clears_stale_epic_and_issue_sidecars(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn.cmd_spawn("w1", "worker", transport=fake_transport, epic="40", issue="42")
    spawn.cmd_stop("w1", transport=fake_transport)
    spawn.cmd_spawn("w1", "worker", transport=fake_transport)
    assert state.read_epic("w1") == ""
    assert state.read_issue("w1") == ""
    assert not state.exists("w1", "epic")
    assert not state.exists("w1", "issue")


def test_cmd_resume_preserves_epic_and_issue_sidecars(
    paths: Paths, fake_transport: FakeTransport, fake_pi: Path
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn.cmd_spawn("w1", "worker", transport=fake_transport, epic="40", issue="42")
    spawn.cmd_stop("w1", transport=fake_transport)
    spawn.cmd_resume("w1", transport=fake_transport)
    assert state.read_epic("w1") == "40"
    assert state.read_issue("w1") == "42"
    assert (paths.run_dir / "w1.epic").read_text(encoding="utf-8") == "40\n"
    assert (paths.run_dir / "w1.issue").read_text(encoding="utf-8") == "42\n"


def test_cmd_resume_rollback_restores_epic_and_issue_sidecars(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn.cmd_spawn("w1", "worker", transport=fake_transport, epic="40", issue="42")
    spawn.cmd_stop("w1", transport=fake_transport)
    original = spawn._spawn_admitted

    def failing_spawn(*args: Any, **kwargs: Any) -> Any:
        original(*args, **kwargs)
        state.write_epic("w1", "999")
        state.write_issue("w1", "888")
        raise HdError("launch failed after start")

    monkeypatch.setattr(spawn, "_spawn_admitted", failing_spawn)
    with pytest.raises(HdError, match="launch failed after start"):
        spawn.cmd_resume("w1", transport=fake_transport)
    assert state.read_epic("w1") == "40"
    assert state.read_issue("w1") == "42"


def test_cmd_resume_rollback_removes_new_epic_and_issue_sidecars(
    paths: Paths,
    fake_transport: FakeTransport,
    fake_pi: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    write_config(paths, {"default": {"harness": "pi", "model": "prov/m1"}})
    spawn.cmd_spawn("w1", "worker", transport=fake_transport)
    spawn.cmd_stop("w1", transport=fake_transport)
    original = spawn._spawn_admitted

    def failing_spawn(*args: Any, **kwargs: Any) -> Any:
        original(*args, **kwargs)
        state.write_epic("w1", "999")
        state.write_issue("w1", "888")
        raise HdError("launch failed after start")

    monkeypatch.setattr(spawn, "_spawn_admitted", failing_spawn)
    with pytest.raises(HdError, match="launch failed after start"):
        spawn.cmd_resume("w1", transport=fake_transport)
    assert state.read_epic("w1") == ""
    assert state.read_issue("w1") == ""
    assert not state.exists("w1", "epic")
    assert not state.exists("w1", "issue")
