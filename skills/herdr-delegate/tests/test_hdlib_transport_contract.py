from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import sys
import time
import types
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib import gitops, transport

SKILL = Path(__file__).resolve().parents[1]
PI_FAKE = SKILL / "tests" / "pyfake" / "pi"
HEADER = "provider  model  context  max-out  thinking  images"


def run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "sub").mkdir(parents=True)
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    assert run_git(repo, "init", "-q").returncode == 0
    assert run_git(repo, "add", "tracked.txt").returncode == 0
    return repo


def sample_status(name: str = "w1") -> transport.WorkerStatus:
    return transport.WorkerStatus(
        name=name,
        liveness="alive",
        state="working",
        tool=None,
        ctx="ctx",
        session_file="session.jsonl",
        generation=1,
        blocked_ui=transport.BlockedUi(id="ui1", method="select", title="Pick", timeout_ms=1000),
    )


def sample_launch(tmp_path: Path) -> transport.WorkerLaunch:
    return transport.WorkerLaunch(
        run_dir=tmp_path,
        name="w1",
        cwd=tmp_path,
        model="prov/m1",
        thinking=None,
        tools=("read",),
        system_prompts=(tmp_path / "role.md",),
        extensions=(),
        session_dir=tmp_path / "sessions",
        resume_session=None,
        extra_env=(("KEY", "value"),),
        progress_target=transport.ProgressTarget(
            env_var="HERDR_WORKSPACE_ID", value="ws1", workspace_key="ws1"
        ),
        progress_sink=transport.ProgressSinkSpec(kind="none", run_root=str(tmp_path)),
    )


class StubWaitHandle:
    def __init__(self, result: transport.TurnResult) -> None:
        self._result = result
        self.cancelled = False

    def wait(self, timeout_s: float | None = None) -> transport.TurnResult | None:
        return self._result

    def cancel(self) -> None:
        self.cancelled = True


class StubProgressSink:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def refresh(
        self,
        target: transport.ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: transport.WorkerStatus | None,
    ) -> None:
        self.calls.append(f"refresh:{name}")

    def clear_worker(
        self, target: transport.ProgressTarget | None, run_dir: Path, name: str
    ) -> None:
        self.calls.append(f"clear:{name}")


class StubWorkerTransport:
    def __init__(self, status: transport.WorkerStatus, handle: transport.WaitHandle) -> None:
        self._status = status
        self._handle = handle
        self.acked: list[int] = []

    def spawn(self, launch: transport.WorkerLaunch) -> transport.WorkerStatus:
        return self._status

    def prompt(self, run_dir: Path, name: str, text: str) -> int:
        return 42

    def wait_handle(self, run_dir: Path, name: str, turn_id: int) -> transport.WaitHandle:
        return self._handle

    def ack_turn(self, run_dir: Path, name: str, turn_id: int) -> None:
        self.acked.append(turn_id)

    def probe(self, run_dir: Path, name: str) -> transport.Liveness:
        return "alive"

    def status(self, run_dir: Path, name: str) -> transport.WorkerStatus:
        return self._status

    def peek(self, run_dir: Path, name: str, lines: int) -> str:
        return f"{name}:{lines}"

    def abort(self, run_dir: Path, name: str) -> None:
        return None

    def stop(self, run_dir: Path, name: str) -> None:
        return None


def test_gitops_snapshot_toplevel_tree_root_and_json_field(tmp_path: Path) -> None:
    repo = make_repo(tmp_path)
    before = gitops.snapshot_tree(repo)
    assert len(before) == 40
    assert all(character in "0123456789abcdef" for character in before)
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    after = gitops.snapshot_tree(repo)
    assert len(after) == 40
    assert after != before

    top = gitops.git_toplevel(repo / "sub")
    assert top is not None
    assert top.resolve() == repo.resolve()
    assert gitops.tree_root(repo / "sub").resolve() == repo.resolve()
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitops.tree_root(plain) == plain
    assert gitops.git_toplevel(plain) is None

    index_file = tmp_path / "index"
    assert gitops._git_env(index_file)["GIT_INDEX_FILE"] == str(index_file)
    assert gitops._git(None, repo, "rev-parse", "--git-dir").returncode == 0

    ok = subprocess.CompletedProcess[str](
        args=[], returncode=0, stdout='{"a": {"b": 5}}', stderr=""
    )
    failed = subprocess.CompletedProcess[str](args=[], returncode=1, stdout='{"a": 1}', stderr="")
    broken = subprocess.CompletedProcess[str](args=[], returncode=0, stdout="nope", stderr="")
    assert gitops.json_field(ok, "a", "b") == 5
    assert gitops.json_field(ok, "a", "missing") is None
    assert gitops.json_field(failed, "a") is None
    assert gitops.json_field(broken, "a") is None
    assert gitops.json_field(ok, "a") == {"b": 5}
    assert gitops.json_field(ok) == {"a": {"b": 5}}


def test_transport_frozen_dataclasses_and_protocol_assignment(tmp_path: Path) -> None:
    launch = sample_launch(tmp_path)
    status = sample_status()
    turn = transport.TurnResult(
        turn_id=42,
        generation=1,
        status="done",
        text="result",
        error=None,
        ctx="ctx",
        blocked_ui=status.blocked_ui,
        session_file="session.jsonl",
    )
    handle: transport.WaitHandle = StubWaitHandle(turn)
    sink: transport.ProgressSink = StubProgressSink()
    worker: transport.WorkerTransport = StubWorkerTransport(status, handle)

    assert worker.spawn(launch) == status
    assert worker.prompt(tmp_path, "w1", "go") == 42
    assert worker.wait_handle(tmp_path, "w1", 42).wait(timeout_s=1.0) == turn
    worker.wait_handle(tmp_path, "w1", 42).cancel()
    worker.ack_turn(tmp_path, "w1", 42)
    assert worker.probe(tmp_path, "w1") == "alive"
    assert worker.status(tmp_path, "w1") == status
    assert worker.peek(tmp_path, "w1", 3) == "w1:3"
    worker.abort(tmp_path, "w1")
    worker.stop(tmp_path, "w1")
    sink.refresh(launch.progress_target, tmp_path, "w1", status)
    sink.clear_worker(None, tmp_path, "w1")
    assert cast(StubProgressSink, sink).calls == ["refresh:w1", "clear:w1"]
    status_field = "name"
    sink_field = "kind"
    with pytest.raises(FrozenInstanceError):
        setattr(status, status_field, "other")
    with pytest.raises(FrozenInstanceError):
        setattr(launch.progress_sink, sink_field, "file_log")


def test_transport_json_round_trip_and_sink_factory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(run_dir: Path, name: str) -> transport.Liveness:
        return "dead"

    target = transport.ProgressTarget(
        env_var="HC_TERMINAL_ID", value="term-1", workspace_key="ws-1"
    )
    target_restored = transport.ProgressTarget.from_dict(
        cast(dict[str, Any], json.loads(json.dumps(target.to_dict())))
    )
    assert target_restored == target

    none_spec = transport.ProgressSinkSpec(kind="none", run_root=str(tmp_path))
    none_restored = transport.ProgressSinkSpec.from_dict(
        cast(dict[str, Any], json.loads(json.dumps(none_spec.to_dict())))
    )
    assert none_restored == none_spec
    assert none_restored.log_path is None

    log_path = tmp_path / "progress.jsonl"
    file_spec = transport.ProgressSinkSpec(
        kind="file_log", run_root=str(tmp_path), log_path=str(log_path)
    )
    file_restored = transport.ProgressSinkSpec.from_dict(
        cast(dict[str, Any], json.loads(json.dumps(file_spec.to_dict())))
    )
    assert file_restored == file_spec

    none_sink = transport.make_progress_sink(none_spec, probe)
    assert isinstance(none_sink, transport.NullProgressSink)

    file_sink = transport.make_progress_sink(file_spec, probe)
    assert isinstance(file_sink, transport.FileLogProgressSink)
    status = sample_status()
    file_sink.refresh(target, tmp_path, "w1", status)
    file_sink.clear_worker(target, tmp_path, "w1")
    records = jsonl_records(log_path)
    assert [record["event"] for record in records] == ["refresh", "clear_worker"]
    assert records[0]["name"] == "w1"
    assert records[0]["status"]["name"] == "w1"
    assert records[0]["status"]["blocked_ui"]["id"] == "ui1"
    assert records[1]["target"]["value"] == "term-1"

    created: list[str] = []

    def create_sink(
        spec: transport.ProgressSinkSpec,
        probe_fn: Any,
    ) -> transport.ProgressSink:
        created.append(spec.kind)
        assert probe_fn(tmp_path, "w1") == "dead"
        return transport.NullProgressSink()

    module = types.ModuleType("hdlib.progress")
    module.__dict__["create_sink"] = create_sink
    monkeypatch.setitem(sys.modules, "hdlib.progress", module)
    sheprd_spec = transport.ProgressSinkSpec(kind="sheprd", run_root=str(tmp_path))
    sheprd_sink = transport.make_progress_sink(sheprd_spec, probe)
    assert isinstance(sheprd_sink, transport.NullProgressSink)
    assert created == ["sheprd"]


def run_fake(
    fake_dir: Path,
    cwd: Path,
    args: list[str],
    input_bytes: bytes | None = None,
    executable: Path = PI_FAKE,
    env_extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    environment = dict(os.environ)
    environment["FAKE_DIR"] = str(fake_dir)
    environment.update(env_extra or {})
    return subprocess.run(
        [str(executable), *args],
        input=input_bytes,
        cwd=str(cwd),
        env=environment,
        capture_output=True,
        timeout=15,
        check=False,
    )


def popen_fake(
    fake_dir: Path,
    cwd: Path,
    args: list[str],
    executable: Path = PI_FAKE,
    env_extra: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    environment = dict(os.environ)
    environment["FAKE_DIR"] = str(fake_dir)
    environment.update(env_extra or {})
    return subprocess.Popen(
        [str(executable), *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        env=environment,
    )


class FrameReader:
    def __init__(self, process: subprocess.Popen[bytes]) -> None:
        assert process.stdout is not None
        self._fd = process.stdout.fileno()
        self._buffer = bytearray()

    def poll(self, timeout: float) -> bool:
        if b"\n" in self._buffer:
            return True
        readable, _, _ = select.select([self._fd], [], [], timeout)
        if not readable:
            return False
        chunk = os.read(self._fd, 65536)
        if not chunk:
            return False
        self._buffer += chunk
        return b"\n" in self._buffer

    def read_frame(self, timeout: float = 5.0) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "no RPC frame arrived in time"
            assert self.poll(remaining), "no RPC frame arrived in time"
        line, _, rest = bytes(self._buffer).partition(b"\n")
        self._buffer = bytearray(rest)
        parsed = json.loads(line.decode("utf-8"))
        assert isinstance(parsed, dict)
        return cast(dict[str, Any], parsed)

    def read_rest(self) -> list[dict[str, Any]]:
        while True:
            chunk = os.read(self._fd, 65536)
            if not chunk:
                break
            self._buffer += chunk
        return rpc_frames(bytes(self._buffer))


def encode_commands(commands: list[dict[str, Any]]) -> bytes:
    lines = [json.dumps(command, ensure_ascii=False).encode("utf-8") for command in commands]
    return b"\n".join(lines) + b"\n"


def jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for line in path.read_bytes().split(b"\n"):
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            continue
        parsed = json.loads(line.decode("utf-8"))
        assert isinstance(parsed, dict)
        records.append(cast(dict[str, Any], parsed))
    return records


def rpc_frames(raw: bytes) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for line in raw.split(b"\n"):
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line.strip():
            continue
        parsed = json.loads(line.decode("utf-8"))
        assert isinstance(parsed, dict)
        frames.append(cast(dict[str, Any], parsed))
    return frames


def contains_exact(value: Any, target: str) -> bool:
    if isinstance(value, str):
        return value == target
    if isinstance(value, list):
        return any(contains_exact(item, target) for item in value)
    if isinstance(value, dict):
        return any(contains_exact(item, target) for item in value.values())
    return False


def assistant_record(text: str, stop_reason: str = "stop") -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 1, "output": 2, "cacheRead": 0, "cacheWrite": 0},
        "stopReason": stop_reason,
    }
    return {"type": "message_end", "message": message}


def test_fake_pi_list_models_and_unsupported(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    (fake_dir / "pi-models").write_text("prov m1\nexample m2\n", encoding="utf-8")
    listed = run_fake(fake_dir, cwd, ["--list-models"])
    assert listed.returncode == 0, listed.stderr
    expected = HEADER + "\nprov  m1  1M  64K  yes  yes\nexample  m2  1M  64K  yes  yes\n"
    assert listed.stdout.decode("utf-8") == expected
    assert (fake_dir / "pi.calls").read_text(encoding="utf-8") == "--list-models\n"

    bogus = run_fake(fake_dir, cwd, ["--bogus"])
    assert bogus.returncode == 2
    assert b"unsupported call" in bogus.stderr


def test_fake_pi_rpc_get_state_prompt_ui_and_session(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    session = tmp_path / "sessions" / "w1.jsonl"
    prompt = "line1\u2028line2"
    commands: list[dict[str, Any]] = [
        {"id": "c1", "type": "get_state"},
        {"id": "p1", "type": "prompt", "message": prompt},
        {"type": "extension_ui_response", "id": "u1", "cancelled": True},
    ]
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--session", str(session), "--name", "w1"],
        input_bytes=encode_commands(commands),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    assert frames[0]["id"] == "c1"
    assert frames[0]["command"] == "get_state"
    assert frames[0]["success"] is True
    assert contains_exact(frames, prompt)
    raw_frames = [line for line in result.stdout.split(b"\n") if line.strip()]
    prompt_frames = [line for line in raw_frames if prompt.encode("utf-8") in line]
    assert prompt_frames
    assert all(len(line.split(b"\n")) == 1 for line in prompt_frames)

    agent_dir = fake_dir / "agents" / "w1"
    ui_records = jsonl_records(agent_dir / "ui-responses.jsonl")
    assert ui_records == [{"type": "extension_ui_response", "id": "u1", "cancelled": True}]
    assert (agent_dir / "last-prompt").read_bytes().decode("utf-8") == prompt
    turns = jsonl_records(agent_dir / "turns.jsonl")
    assert turns[0]["prompt"] == prompt
    argv = json.loads((agent_dir / "argv.json").read_text(encoding="utf-8"))
    assert argv == ["--mode", "rpc", "--session", str(session), "--name", "w1"]
    env = json.loads((agent_dir / "env.json").read_text(encoding="utf-8"))
    assert env["FAKE_DIR"] == str(fake_dir)

    session_records = jsonl_records(session)
    assert session_records[0]["message"]["role"] == "user"
    assert session_records[0]["message"]["content"] == prompt
    assert session_records[1]["message"]["role"] == "assistant"


def test_fake_pi_rpc_interactive_response_and_crlf(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    environment = dict(os.environ)
    environment["FAKE_DIR"] = str(fake_dir)
    process = subprocess.Popen(
        [str(PI_FAKE), "--mode", "rpc", "--name", "w1"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        env=environment,
    )
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        process.stdin.write(b'{"id": "c1", "type": "get_state"}\r\n')
        process.stdin.flush()
        readable, _, _ = select.select([process.stdout], [], [], 5.0)
        assert readable, "get_state response did not arrive before EOF"
        first = json.loads(process.stdout.readline().decode("utf-8"))
        assert first["id"] == "c1"
        prompt = "left\u2029right"
        process.stdin.write(encode_commands([{"id": "p1", "type": "prompt", "message": prompt}]))
        process.stdin.flush()
        process.stdin.close()
        rest = process.stdout.read() or b""
        assert process.wait(timeout=5) == 0
        assert contains_exact(rpc_frames(rest), prompt)
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_fake_pi_rpc_abort_stats_and_session_persistence(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    session = tmp_path / "session.jsonl"
    args = ["--mode", "rpc", "--session", str(session), "--name", "w1"]
    first = run_fake(
        fake_dir,
        cwd,
        args,
        input_bytes=encode_commands(
            [
                {"id": "p1", "type": "prompt", "message": "first"},
                {"id": "a1", "type": "abort"},
            ]
        ),
    )
    assert first.returncode == 0, first.stderr
    first_frames = rpc_frames(first.stdout)
    assert any(frame.get("command") == "abort" for frame in first_frames)
    assert any(frame.get("type") == "aborted" for frame in first_frames)

    second = run_fake(
        fake_dir,
        cwd,
        args,
        input_bytes=encode_commands(
            [
                {"id": "s1", "type": "get_session_stats"},
                {"id": "p2", "type": "prompt", "message": "second"},
            ]
        ),
    )
    assert second.returncode == 0, second.stderr
    second_frames = rpc_frames(second.stdout)
    stats = [frame for frame in second_frames if frame.get("command") == "get_session_stats"][0]
    assert stats["id"] == "s1"
    assert stats["data"]["userMessages"] == 1
    assert stats["data"]["messageCount"] == 2
    session_records = jsonl_records(session)
    users = [
        record["message"]["content"]
        for record in session_records
        if isinstance(record.get("message"), dict) and record["message"].get("role") == "user"
    ]
    assert users == ["first", "second"]


def test_fake_pi_rpc_dynamic_hook_from_copied_skill(tmp_path: Path) -> None:
    copied = tmp_path / "elsewhere" / "copied-skill"
    shutil.copytree(SKILL, copied, ignore=shutil.ignore_patterns("__pycache__"))
    executable = copied / "tests" / "pyfake" / "pi"
    assert os.access(executable, os.X_OK)

    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    session = tmp_path / "session.jsonl"
    hook_body = "\n".join(
        [
            "#!/usr/bin/env python3",
            "import json",
            "import os",
            "import sys",
            "from pathlib import Path",
            "payload = json.loads(sys.stdin.readline())",
            "prompt = payload['prompt']",
            "assert os.environ['FAKE_RPC_PROMPT'] == prompt",
            "assert sys.argv[1] == 'w1'",
            "assert sys.argv[3] == '1'",
            "Path('hook-output.txt').write_text(prompt, encoding='utf-8')",
            "Path('hook-saw-session.txt').write_text(",
            "    str(Path(payload['session']).is_file()), encoding='utf-8')",
            "print(json.dumps({'type': 'tool_execution_start', 'toolName': 'write'},",
            "                 ensure_ascii=False))",
            "print(json.dumps({'type': 'message_end', 'message': {",
            "    'role': 'assistant',",
            "    'content': [{'type': 'text', 'text': 'hook done'}],",
            "    'stopReason': 'stop'}} , ensure_ascii=False))",
            "print(json.dumps({'type': 'agent_settled'}))",
            "",
        ]
    )
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text(hook_body, encoding="utf-8")
    hook.chmod(0o755)

    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--session", str(session), "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "make the file"}]),
        executable=executable,
    )
    assert result.returncode == 0, result.stderr
    assert (cwd / "hook-output.txt").read_text(encoding="utf-8") == "make the file"
    assert (cwd / "hook-saw-session.txt").read_text(encoding="utf-8") == "True"
    frames = rpc_frames(result.stdout)
    types_seen = [frame.get("type") for frame in frames]
    assert "tool_execution_start" in types_seen
    assert types_seen.index("tool_execution_start") < types_seen.index("message_end")
    assert types_seen.index("message_end") < types_seen.index("agent_settled")
    agent_dir = fake_dir / "agents" / "w1"
    assert (agent_dir / "last-prompt").read_text(encoding="utf-8") == "make the file"
    assert jsonl_records(agent_dir / "turns.jsonl")[0]["prompt"] == "make the file"
    assert (agent_dir / "env.json").is_file()
    assert (agent_dir / "argv.json").is_file()


def test_fake_pi_rpc_scripted_fixture_replay(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    expected: list[dict[str, Any]] = [
        {"type": "retry", "attempt": 1, "turn": 1},
        {"type": "extension_error", "error": "boom", "turn": 1},
        {"type": "agent_settled", "turn": 1},
        {
            "type": "extension_ui_request",
            "id": "ui1",
            "method": "select",
            "title": "Pick",
            "turn": 2,
        },
        assistant_record("provider down", stop_reason="error"),
        {"type": "agent_settled", "disposition": "handled", "turn": 2},
        {"type": "turn_end", "disposition": "handled", "turn": 3},
        {"type": "agent_settled", "turn": 3},
    ]
    # assistant_record needs its turn filter to match the other turn-2 events.
    expected[4] = {**expected[4], "turn": 2}
    fixture = fake_dir / "rpc-fixture.jsonl"
    fixture.write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in expected),
        encoding="utf-8",
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands(
            [
                {"id": "p1", "type": "prompt", "message": "retry please"},
                {"id": "p2", "type": "prompt", "message": "fail please"},
                {"id": "p3", "type": "prompt", "message": "dialog please"},
            ]
        ),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    events = [frame for frame in frames if frame.get("type") != "response"]
    stripped = [{key: value for key, value in event.items() if key != "turn"} for event in events]
    wanted = [{key: value for key, value in event.items() if key != "turn"} for event in expected]
    assert stripped == wanted


def test_fake_pi_rpc_scripted_json_turns_fixture(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    payload = {
        "turns": [
            [{"event": {"type": "retry", "attempt": 2}}, {"type": "agent_settled"}],
            [{"type": "agent_settled", "disposition": "handled"}],
        ]
    }
    (fake_dir / "rpc-fixture.json").write_text(json.dumps(payload), encoding="utf-8")
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands(
            [
                {"id": "p1", "type": "prompt", "message": "one"},
                {"id": "p2", "type": "prompt", "message": "two"},
            ]
        ),
    )
    assert result.returncode == 0, result.stderr
    events = [frame for frame in rpc_frames(result.stdout) if frame.get("type") != "response"]
    assert events == [
        {"type": "retry", "attempt": 2},
        {"type": "agent_settled"},
        {"type": "agent_settled", "disposition": "handled"},
    ]


def test_fake_pi_rpc_scripted_crash(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    (fake_dir / "rpc-fixture.jsonl").write_text(
        '{"type": "message_start", "message": {"role": "assistant", "content": []}}\n'
        '{"crash": true, "exit_code": 3}\n'
        '{"type": "agent_settled"}\n',
        encoding="utf-8",
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "boom"}]),
    )
    assert result.returncode == 3
    frames = rpc_frames(result.stdout)
    assert [frame.get("type") for frame in frames] == ["response", "message_start"]


def test_fake_pi_rpc_refractory_ignores_eof(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    (fake_dir / "rpc-fixture.jsonl").write_text(
        '{"type": "message_start"}\n{"ignore_eof": true}\n', encoding="utf-8"
    )
    environment = dict(os.environ)
    environment["FAKE_DIR"] = str(fake_dir)
    process = subprocess.Popen(
        [str(PI_FAKE), "--mode", "rpc", "--name", "w1"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        env=environment,
    )
    try:
        assert process.stdin is not None
        process.stdin.write(encode_commands([{"id": "p1", "type": "prompt", "message": "stay"}]))
        process.stdin.flush()
        process.stdin.close()
        time.sleep(0.4)
        assert process.poll() is None
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=5)


def write_fixture(fake_dir: Path, events: list[dict[str, Any]]) -> None:
    (fake_dir / "rpc-fixture.jsonl").write_text(
        "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events),
        encoding="utf-8",
    )


def test_fake_pi_rpc_custom_prompt_response_failure(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    write_fixture(
        fake_dir,
        [
            {"type": "response", "command": "prompt", "success": False, "error": "rejected"},
            {"type": "agent_settled"},
        ],
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    expected = {
        "id": "p1",
        "type": "response",
        "command": "prompt",
        "success": False,
        "error": "rejected",
    }
    assert frames[0] == expected
    prompt_responses = [
        frame
        for frame in frames
        if frame.get("type") == "response" and frame.get("command") == "prompt"
    ]
    assert prompt_responses == [expected]


def test_fake_pi_rpc_custom_prompt_response_handled(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    write_fixture(
        fake_dir,
        [
            {
                "type": "response",
                "command": "prompt",
                "success": True,
                "data": {"disposition": "handled"},
            },
            {"type": "agent_settled"},
        ],
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    assert frames[0]["id"] == "p1"
    assert frames[0]["success"] is True
    assert frames[0]["data"]["disposition"] == "handled"
    prompt_responses = [
        frame
        for frame in frames
        if frame.get("type") == "response" and frame.get("command") == "prompt"
    ]
    assert len(prompt_responses) == 1


def test_fake_pi_rpc_crash_writes_stderr(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    write_fixture(
        fake_dir,
        [
            {"type": "message_start", "message": {"role": "assistant", "content": []}},
            {"crash": True, "exit_code": 1, "stderr": "boom\n"},
            {"type": "agent_settled"},
        ],
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 1
    assert result.stderr.decode("utf-8") == "boom\n"
    frames = rpc_frames(result.stdout)
    assert [frame.get("type") for frame in frames] == ["response", "message_start"]


def test_fake_pi_rpc_stall_get_state_delays_response(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    process = popen_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        env_extra={"FAKE_RPC_STALL_GET_STATE": "0.3"},
    )
    reader = FrameReader(process)
    try:
        assert process.stdin is not None
        started = time.monotonic()
        process.stdin.write(encode_commands([{"id": "c1", "type": "get_state"}]))
        process.stdin.flush()
        frame = reader.read_frame()
        elapsed = time.monotonic() - started
        assert frame["id"] == "c1"
        assert elapsed >= 0.29
        process.stdin.close()
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_fake_pi_rpc_stall_get_state_indefinite_until_killed(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    process = popen_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        env_extra={"FAKE_RPC_STALL_GET_STATE": "1", "FAKE_RPC_IGNORE_EOF": "1"},
    )
    reader = FrameReader(process)
    try:
        assert process.stdin is not None
        process.stdin.write(encode_commands([{"id": "c1", "type": "get_state"}]))
        process.stdin.flush()
        time.sleep(0.4)
        assert process.poll() is None
        assert not reader.poll(0.2)
        process.kill()
        assert process.wait(timeout=5) == -9
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def ui_wait_fixture() -> list[dict[str, Any]]:
    return [
        {"type": "extension_ui_request", "id": "u1", "method": "select", "title": "Pick"},
        {"wait_for_ui_response": True},
        assistant_record("answered"),
        {"type": "agent_settled"},
    ]


def test_fake_pi_rpc_wait_for_ui_response(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    write_fixture(fake_dir, ui_wait_fixture())
    process = popen_fake(fake_dir, cwd, ["--mode", "rpc", "--name", "w1"])
    reader = FrameReader(process)
    try:
        assert process.stdin is not None
        process.stdin.write(encode_commands([{"id": "p1", "type": "prompt", "message": "pick"}]))
        process.stdin.flush()
        assert reader.read_frame()["command"] == "prompt"
        request = reader.read_frame()
        assert request["type"] == "extension_ui_request"
        assert request["id"] == "u1"
        assert not reader.poll(0.3)
        agent_dir = fake_dir / "agents" / "w1"
        assert jsonl_records(agent_dir / "ui-responses.jsonl") == []
        process.stdin.write(
            encode_commands([{"type": "extension_ui_response", "id": "u1", "cancelled": True}])
        )
        process.stdin.flush()
        seen: list[dict[str, Any]] = []
        while True:
            frame = reader.read_frame()
            seen.append(frame)
            if frame.get("type") == "agent_settled":
                break
        assert [frame.get("type") for frame in seen] == ["message_end", "agent_settled"]
        assert jsonl_records(agent_dir / "ui-responses.jsonl") == [
            {"type": "extension_ui_response", "id": "u1", "cancelled": True}
        ]
        process.stdin.close()
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_fake_pi_rpc_wait_for_ui_response_eof(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    write_fixture(fake_dir, ui_wait_fixture())
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "pick"}]),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    assert [frame.get("type") for frame in frames][-1] == "agent_settled"
    assert jsonl_records(fake_dir / "agents" / "w1" / "ui-responses.jsonl") == []


def test_fake_pi_rpc_hook_streams_and_custom_response(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    hook_body = "\n".join(
        [
            "#!/usr/bin/env python3",
            "import json",
            "import sys",
            "import time",
            "sys.stdin.readline()",
            "print(json.dumps({'type': 'response', 'command': 'prompt',"
            " 'success': True, 'data': {'disposition': 'handled'}}), flush=True)",
            "print(json.dumps({'type': 'tool_execution_start', 'toolName': 'write'}),",
            "      flush=True)",
            "time.sleep(2)",
            "print(json.dumps({'type': 'message_end', 'message': {",
            "    'role': 'assistant',",
            "    'content': [{'type': 'text', 'text': 'streamed'}],",
            "    'stopReason': 'stop'}}), flush=True)",
            "print(json.dumps({'type': 'agent_settled'}), flush=True)",
            "",
        ]
    )
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text(hook_body, encoding="utf-8")
    hook.chmod(0o755)
    process = popen_fake(fake_dir, cwd, ["--mode", "rpc", "--name", "w1"])
    reader = FrameReader(process)
    try:
        assert process.stdin is not None
        started = time.monotonic()
        process.stdin.write(encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]))
        process.stdin.flush()
        response = reader.read_frame()
        assert response["id"] == "p1"
        assert response["data"]["disposition"] == "handled"
        tool = reader.read_frame()
        elapsed = time.monotonic() - started
        assert tool["type"] == "tool_execution_start"
        assert elapsed < 1.5
        assert not reader.poll(0.3)
        process.stdin.close()
        rest = reader.read_rest()
        assert process.wait(timeout=10) == 0
        rest_types = [frame.get("type") for frame in rest]
        assert rest_types == ["message_end", "agent_settled"]
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_fake_pi_rpc_hook_receives_ui_response_live(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    hook_body = "\n".join(
        [
            "#!/usr/bin/env python3",
            "import json",
            "import sys",
            "import time",
            "from pathlib import Path",
            "payload = json.loads(sys.stdin.readline())",
            "print(json.dumps({'type': 'extension_ui_request', 'id': 'u1',",
            "                  'method': 'select', 'title': 'Pick'}), flush=True)",
            "agent_dir = Path(payload['agent_dir'])",
            "deadline = time.time() + 2",
            "found = False",
            "while time.time() < deadline:",
            "    try:",
            "        text = (agent_dir / 'ui-responses.jsonl').read_text(encoding='utf-8')",
            "    except OSError:",
            "        text = ''",
            "    if '\"u1\"' in text:",
            "        found = True",
            "        break",
            "    time.sleep(0.05)",
            "print(json.dumps({'type': 'hook_saw_ui', 'found': found}), flush=True)",
            "print(json.dumps({'type': 'message_end', 'message': {",
            "    'role': 'assistant',",
            "    'content': [{'type': 'text', 'text': 'answered'}],",
            "    'stopReason': 'stop'}}), flush=True)",
            "print(json.dumps({'type': 'agent_settled'}), flush=True)",
            "",
        ]
    )
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text(hook_body, encoding="utf-8")
    hook.chmod(0o755)
    process = popen_fake(fake_dir, cwd, ["--mode", "rpc", "--name", "w1"])
    reader = FrameReader(process)
    try:
        assert process.stdin is not None
        process.stdin.write(encode_commands([{"id": "p1", "type": "prompt", "message": "pick"}]))
        process.stdin.flush()
        assert reader.read_frame()["command"] == "prompt"
        request = reader.read_frame()
        assert request["type"] == "extension_ui_request"
        assert request["id"] == "u1"
        process.stdin.write(
            encode_commands([{"type": "extension_ui_response", "id": "u1", "cancelled": True}])
        )
        process.stdin.flush()
        seen: list[dict[str, Any]] = []
        while True:
            frame = reader.read_frame()
            seen.append(frame)
            if frame.get("type") == "agent_settled":
                break
        saw = [frame for frame in seen if frame.get("type") == "hook_saw_ui"]
        assert saw == [{"type": "hook_saw_ui", "found": True}]
        agent_dir = fake_dir / "agents" / "w1"
        assert jsonl_records(agent_dir / "ui-responses.jsonl") == [
            {"type": "extension_ui_response", "id": "u1", "cancelled": True}
        ]
        process.stdin.close()
        assert process.wait(timeout=5) == 0
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_fake_pi_rpc_hook_abort_serviced_live(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    hook_body = "\n".join(
        [
            "#!/usr/bin/env python3",
            "import json",
            "import sys",
            "import time",
            "sys.stdin.readline()",
            "print(json.dumps({'type': 'extension_ui_request', 'id': 'u1'}), flush=True)",
            "time.sleep(1.5)",
            "print(json.dumps({'type': 'message_end', 'message': {",
            "    'role': 'assistant',",
            "    'content': [{'type': 'text', 'text': 'late'}],",
            "    'stopReason': 'stop'}}), flush=True)",
            "print(json.dumps({'type': 'agent_settled'}), flush=True)",
            "",
        ]
    )
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text(hook_body, encoding="utf-8")
    hook.chmod(0o755)
    process = popen_fake(fake_dir, cwd, ["--mode", "rpc", "--name", "w1"])
    reader = FrameReader(process)
    try:
        assert process.stdin is not None
        process.stdin.write(encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]))
        process.stdin.flush()
        assert reader.read_frame()["command"] == "prompt"
        assert reader.read_frame()["type"] == "extension_ui_request"
        started = time.monotonic()
        process.stdin.write(encode_commands([{"id": "a1", "type": "abort"}]))
        process.stdin.flush()
        abort_response = reader.read_frame()
        aborted = reader.read_frame()
        elapsed = time.monotonic() - started
        assert abort_response["command"] == "abort"
        assert abort_response["id"] == "a1"
        assert aborted == {"type": "aborted"}
        assert elapsed < 1.2
        assert process.poll() is None
        process.stdin.close()
        rest = reader.read_rest()
        assert process.wait(timeout=10) == 0
        assert [frame.get("type") for frame in rest] == ["message_end", "agent_settled"]
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=5)


def test_fake_pi_rpc_hook_nonzero_exit_propagates(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text("#!/usr/bin/env sh\nexit 42\n", encoding="utf-8")
    hook.chmod(0o755)
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 42
    assert "on-rpc-prompt exited 42" in result.stderr.decode("utf-8")
    frames = rpc_frames(result.stdout)
    assert all(frame.get("type") != "agent_settled" for frame in frames)


def test_fake_pi_rpc_hook_launch_failure_propagates(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text("#!/nonexistent/fake-pi-interp\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 1
    assert "failed to launch" in result.stderr.decode("utf-8")
    frames = rpc_frames(result.stdout)
    assert all(frame.get("type") != "agent_settled" for frame in frames)


def test_fake_pi_rpc_hook_huge_prompt(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    hook_body = "\n".join(
        [
            "#!/usr/bin/env python3",
            "import json",
            "import os",
            "import sys",
            "from pathlib import Path",
            "payload = json.loads(sys.stdin.readline())",
            "Path('hook-prompt-len.txt').write_text(",
            "    str(len(payload['prompt'])), encoding='utf-8')",
            "Path('hook-env-present.txt').write_text(",
            "    str('FAKE_RPC_PROMPT' in os.environ), encoding='utf-8')",
            "print(json.dumps({'type': 'message_end', 'message': {",
            "    'role': 'assistant',",
            "    'content': [{'type': 'text', 'text': 'big'}],",
            "    'stopReason': 'stop'}}), flush=True)",
            "print(json.dumps({'type': 'agent_settled'}), flush=True)",
            "",
        ]
    )
    hook = fake_dir / "on-rpc-prompt"
    hook.write_text(hook_body, encoding="utf-8")
    hook.chmod(0o755)
    prompt = "x" * 100000
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": prompt}]),
    )
    assert result.returncode == 0, result.stderr[:500]
    assert (cwd / "hook-prompt-len.txt").read_text(encoding="utf-8") == "100000"
    assert (cwd / "hook-env-present.txt").read_text(encoding="utf-8") == "False"
    last_prompt = fake_dir / "agents" / "w1" / "last-prompt"
    assert len(last_prompt.read_bytes()) == 100000
    frames = rpc_frames(result.stdout)
    assert frames[-1]["type"] == "agent_settled"


def test_fake_pi_rpc_rejected_prompt_writes_no_session_records(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    session = tmp_path / "sessions" / "w1.jsonl"
    write_fixture(
        fake_dir,
        [{"type": "response", "command": "prompt", "success": False, "error": "rejected"}],
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--session", str(session), "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    assert frames == [
        {
            "id": "p1",
            "type": "response",
            "command": "prompt",
            "success": False,
            "error": "rejected",
        }
    ]
    assert jsonl_records(session) == []


def test_fake_pi_rpc_handled_prompt_without_message_end_writes_only_user(
    tmp_path: Path,
) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    session = tmp_path / "session.jsonl"
    write_fixture(
        fake_dir,
        [
            {
                "type": "response",
                "command": "prompt",
                "success": True,
                "data": {"disposition": "handled"},
            },
            {"type": "agent_settled"},
        ],
    )
    result = run_fake(
        fake_dir,
        cwd,
        ["--mode", "rpc", "--session", str(session), "--name", "w1"],
        input_bytes=encode_commands([{"id": "p1", "type": "prompt", "message": "go"}]),
    )
    assert result.returncode == 0, result.stderr
    records = jsonl_records(session)
    assert len(records) == 1
    assert records[0]["message"]["role"] == "user"
    assert records[0]["message"]["content"] == "go"


def test_fake_pi_rpc_rejects_bogus_flag(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    result = run_fake(fake_dir, cwd, ["--mode", "rpc", "--bogus"], input_bytes=b"")
    assert result.returncode == 2
    assert "fake pi: unsupported flag: --bogus" in result.stderr.decode("utf-8")


def test_fake_pi_rpc_accepts_real_launch_flags(tmp_path: Path) -> None:
    fake_dir = tmp_path / "fake"
    fake_dir.mkdir()
    cwd = tmp_path / "work"
    cwd.mkdir()
    session = tmp_path / "session.jsonl"
    args = [
        "--mode",
        "rpc",
        "--session",
        str(session),
        "--session-dir",
        str(tmp_path / "sessions"),
        "--model",
        "prov/m1",
        "--provider=prov",
        "--thinking",
        "high",
        "--tools",
        "read,bash",
        "--append-system-prompt",
        "/tmp/r.md",
        "--system-prompt",
        "/tmp/s.md",
        "--extension",
        "/tmp/ext.ts",
        "-e",
        "/tmp/ext2.ts",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--name",
        "w1",
    ]
    result = run_fake(
        fake_dir,
        cwd,
        args,
        input_bytes=encode_commands([{"id": "c1", "type": "get_state"}]),
    )
    assert result.returncode == 0, result.stderr
    frames = rpc_frames(result.stdout)
    assert frames[0]["id"] == "c1"
    assert frames[0]["command"] == "get_state"
