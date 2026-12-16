from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from hdlib.errors import HdError
from hdlib.transport import (
    BlockedUi,
    Liveness,
    TurnResult,
    WorkerLaunch,
    WorkerState,
    WorkerStatus,
)

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL))
TESTS = Path(__file__).resolve().parent
PYFAKE = TESTS / "pyfake"
PANE_ID = "test:p0"
WORKSPACE_ID = "w1"
PROC = Path("/proc")
DEAD_PROCESS_STATES = frozenset({"Z", "X", "x"})
DEFAULT_CONFIG: dict[str, object] = {"default": {"harness": "pi", "model": "prov/m1"}}
REMOVED_PREFIXES = ("HD_", "HERDR_")
REMOVED_NAMES = (
    "FAKE_DIR",
    "FAKE_SHELL_PID",
    "HC_TERMINAL_ID",
    "HD_SESSION",
    "HOME",
    "PI_CODING_AGENT_DIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
)


@dataclass(frozen=True)
class Run:
    argv: list[str]
    returncode: int
    output: str


HOOK_PRELUDE = r"""import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path


def _run_root() -> Path:
    return Path(os.environ["XDG_CACHE_HOME"]) / "herdr-delegate"


def state_file(name: str) -> Path:
    found = sorted(_run_root().rglob(name))
    if not found:
        raise SystemExit(f"no state file {name}")
    return found[0]


_raw_stdin = sys.stdin.read()
try:
    _payload = json.loads(_raw_stdin) if _raw_stdin.strip() else {}
except ValueError:
    _payload = {}
prompt_text = (
    _payload.get("prompt") or _payload.get("message") or os.environ.get("FAKE_RPC_PROMPT", "")
)
_rpc_name = sys.argv[1] if len(sys.argv) > 1 else str(_payload.get("name") or "w1")
session = sys.argv[2] if len(sys.argv) > 2 else str(_payload.get("session") or "")
_match = re.match(r"^(.+)-\d+-[0-9a-fA-F]+$", Path(session).stem) if session else None
target = _match.group(1) if _match else _rpc_name
name = target
_origin = Path(session).parent.parent.name if session else ""
if _origin.startswith("s_"):
    os.environ["HD_SESSION"] = _origin[2:]
    os.environ.pop("HC_TERMINAL_ID", None)
    os.environ.pop("HERDR_PANE_ID", None)
elif _origin.startswith("hc_"):
    os.environ["HC_TERMINAL_ID"] = _origin[3:]
    os.environ.pop("HD_SESSION", None)
    os.environ.pop("HERDR_PANE_ID", None)
elif _origin.startswith("h1_"):
    os.environ["HERDR_PANE_ID"] = _origin[3:]
    os.environ.pop("HD_SESSION", None)
    os.environ.pop("HC_TERMINAL_ID", None)


def counter(name: str) -> int:
    path = Path(os.environ["FAKE_DIR"]) / name
    try:
        return int(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0


def bump(name: str) -> int:
    value = counter(name) + 1
    (Path(os.environ["FAKE_DIR"]) / name).write_text(str(value), encoding="utf-8")
    return value


attempt = bump(f"attempt-{target}")


def emit(payload) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def turn(session_path: str, text: str, stop: str = "stop", error: str = "") -> None:
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
        "stopReason": stop,
    }
    if error:
        message["errorMessage"] = error
    emit({"type": "message_start", "message": {"role": "assistant", "content": []}})
    emit({"type": "message_end", "message": message})
    emit({"type": "turn_end", "message": message, "toolResults": []})
    emit({"type": "agent_end", "messages": [message]})
    emit({"type": "agent_settled"})


def write_session_turn(session_path: str, text: str, stop: str = "stop", error: str = "") -> None:
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
        "stopReason": stop,
    }
    if error:
        message["errorMessage"] = error
    with open(session_path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "message", "message": message}) + "\n")


def payload_path(name: str = "") -> str:
    values = [
        line[len("OUTPUT_FILE: "):]
        for line in prompt_text.splitlines()
        if line.startswith("OUTPUT_FILE: ")
    ]
    return values[-1] if values else ""


def write_payload(name: str = "", text: str = "payload\n") -> None:
    path = payload_path(name)
    if not path:
        return
    target_path = Path(path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(text, encoding="utf-8")


def crash(stderr: str = "") -> None:
    item = {"crash": True}
    if stderr:
        item["stderr"] = stderr
    emit(item)


def partial_turn(text: str, stop: str = "stop", error: str = "") -> None:
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
        "stopReason": stop,
    }
    if error:
        message["errorMessage"] = error
    emit({"type": "message_start", "message": {"role": "assistant", "content": []}})
    emit({"type": "message_end", "message": message})


def settled() -> None:
    emit({"type": "agent_settled"})


def prompt_failure(error: str) -> None:
    emit({"type": "response", "command": "prompt", "success": False, "error": error})


def hold_until_release() -> None:
    release = Path(os.environ["FAKE_DIR"]) / f"release-{target}"
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline and not release.exists():
        time.sleep(0.01)


def blocked_ui(method: str = "select", title: str = "Pick", request_id: str = "ui1") -> None:
    emit(
        {
            "type": "extension_ui_request",
            "id": request_id,
            "requestId": request_id,
            "method": method,
            "title": title,
        }
    )
"""


def wait_for(path: Path, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise AssertionError(f"{path} did not appear within {timeout}s")


def wait_until(predicate: Callable[[], bool], label: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {label}")


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    if not PROC.is_dir():
        return True
    try:
        fields = (PROC / str(pid) / "stat").read_text(encoding="utf-8").split()
    except (FileNotFoundError, ProcessLookupError):
        return False
    except OSError:
        return True
    return len(fields) > 2 and fields[2] not in DEAD_PROCESS_STATES


def base_environment() -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(REMOVED_PREFIXES) and name not in REMOVED_NAMES
    }
    interpreter = str(Path(sys.executable).resolve().parent)
    inherited = environment.get("PATH", os.defpath)
    environment["PATH"] = os.pathsep.join([str(PYFAKE), interpreter, inherited])
    return environment


@dataclass
class HdEnv:
    root: Path
    home: Path
    fake: Path
    cache: Path
    config_path: Path
    repo: Path
    env: dict[str, str]
    hd_path: Path

    @property
    def run_root(self) -> Path:
        return self.cache / "herdr-delegate"

    @property
    def run_dir(self) -> Path:
        return self.run_root / "sessions" / f"h1_{PANE_ID.replace(':', '_')}"

    def child_env(self, overrides: Mapping[str, str | None] | None = None) -> dict[str, str]:
        environment = dict(self.env)
        for name, value in (overrides or {}).items():
            if value is None:
                environment.pop(name, None)
            else:
                environment[name] = value
        return environment

    def hd(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str | None] | None = None,
        timeout: float = 120.0,
        executable: Path | None = None,
    ) -> Run:
        argv = [str(executable or self.hd_path), *args]
        completed = subprocess.run(
            argv,
            cwd=str(cwd or self.repo),
            env=self.child_env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
        return Run(argv=argv, returncode=completed.returncode, output=completed.stdout)

    def pi(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str | None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(PYFAKE / "pi"), *args],
            cwd=str(cwd or self.repo),
            env=self.child_env(env),
            capture_output=True,
            text=True,
        )

    def git(self, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args],
            cwd=str(cwd or self.repo),
            env=self.child_env(),
            capture_output=True,
            text=True,
        )

    def write_config(self, body: object) -> None:
        self.config_path.write_text(json.dumps(body), encoding="utf-8")

    def write_config_text(self, text: str) -> None:
        self.config_path.write_text(text, encoding="utf-8")

    def write_hook(self, name: str, body: str) -> Path:
        path = self.fake / name
        path.write_text("#!/usr/bin/env sh\n" + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def hook(self, name: str, body: str) -> Path:
        path = self.fake / name
        path.write_text("#!/usr/bin/env python3\n" + HOOK_PRELUDE + body, encoding="utf-8")
        path.chmod(0o755)
        return path

    def turn(self, session: Path | str, text: str, stop: str = "stop", error: str = "") -> None:
        message: dict[str, Any] = {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
            "stopReason": stop,
        }
        if error:
            message["errorMessage"] = error
        record = {"type": "message", "message": message}
        with Path(session).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record) + "\n")

    def payload_path(self, name: str) -> str:
        prompt = self.agent_dir(name) / "last-prompt"
        values = [
            line[len("OUTPUT_FILE: ") :]
            for line in prompt.read_text(encoding="utf-8").splitlines()
            if line.startswith("OUTPUT_FILE: ")
        ]
        return values[-1] if values else ""

    def install_sheprd(self, *, status_ok: bool = True) -> Path:
        log = self.fake / "sheprd.log"
        bindir = self.fake / "sheprd-bin"
        bindir.mkdir(exist_ok=True)
        script = bindir / "sheprd"
        status_payload = json.dumps({"host": "h1", "workspace": "ws1"}) if status_ok else "{}"
        body = (
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            + f"_log = {str(log)!r}\n"
            + "_env = {k: v for k, v in sorted(os.environ.items())\n"
            + "    if k in ('HC_TERMINAL_ID', 'HERDR_WORKSPACE_ID')}\n"
            + "with open(_log, 'a', encoding='utf-8') as h:\n"
            + "    h.write(json.dumps({'argv': sys.argv[1:], 'env': _env}, sort_keys=True)\n"
            + "        + chr(10))\n"
            + "if sys.argv[1:] == ['progress', 'status', '--json']:\n"
            + f"    print({status_payload!r})\n"
            + "raise SystemExit(0)\n"
        )
        script.write_text(body, encoding="utf-8")
        script.chmod(0o755)
        return bindir

    def sheprd_calls(self) -> list[dict[str, Any]]:
        log = self.fake / "sheprd.log"
        if not log.is_file():
            return []
        return [
            json.loads(line)
            for line in log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def write_payload(self, name: str, text: str = "payload\n") -> None:
        path = self.payload_path(name)
        if not path:
            return
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    def state_file(self, name: str) -> Path:
        matches = sorted(self.run_root.rglob(name))
        assert matches, f"no state file {name}"
        return matches[0]

    def has_state(self, name: str) -> bool:
        return bool(list(self.run_root.rglob(name)))

    def state_entries(self, name: str) -> list[Path]:
        return sorted(self.run_root.rglob(name))

    def journal_entries(self, event: str = "") -> list[dict[str, Any]]:
        path = self.run_root / "journal.jsonl"
        if not path.is_file():
            return []
        records = [
            json.loads(line)
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        return [record for record in records if not event or record.get("event") == event]

    def prompt_calls(self, name: str = "") -> int:
        total = 0
        for directory in self.agent_dirs(name) if name else self.all_agent_dirs():
            path = directory / "turns.jsonl"
            if path.is_file():
                total += sum(1 for line in path.read_bytes().split(b"\n") if line.strip())
        return total

    def all_agent_dirs(self) -> list[Path]:
        directory = self.fake / "agents"
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.iterdir() if path.is_dir())

    def single_agent_dir(self) -> Path:
        found = self.all_agent_dirs()
        assert found, "fake pi has no agents"
        return max(found, key=lambda path: path.stat().st_mtime_ns)

    def path_without(self, *names: str) -> str:
        farm = Path(tempfile.mkdtemp(dir=self.root, prefix="path-without-"))
        for directory in self.env["PATH"].split(os.pathsep):
            if not directory or not Path(directory).is_dir():
                continue
            for entry in Path(directory).iterdir():
                target = farm / entry.name
                if entry.name in names or target.exists() or target.is_symlink():
                    continue
                target.symlink_to(entry)
        interpreter = str(Path(sys.executable).resolve().parent)
        return os.pathsep.join([str(PYFAKE), interpreter, str(farm)])

    def popen(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str | None] | None = None,
    ) -> subprocess.Popen[str]:
        return subprocess.Popen(
            [str(self.hd_path), *args],
            cwd=str(cwd or self.repo),
            env=self.child_env(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def collected(self, process: subprocess.Popen[str], timeout: float = 60.0) -> Run:
        stdout, _ = process.communicate(timeout=timeout)
        return Run(argv=cast(list[str], process.args), returncode=process.returncode, output=stdout)

    def agent_prompt_text(self) -> str:
        return (self.single_agent_dir() / "last-prompt").read_text(encoding="utf-8")

    def calls(self) -> list[list[str]]:
        log = self.fake / "pi.calls"
        if not log.is_file():
            return []
        return [
            line.split() for line in log.read_text(encoding="utf-8").splitlines() if line.strip()
        ]

    def calls_matching(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls() if tuple(call[: len(prefix)]) == prefix]

    def pane_calls(self) -> int:
        return 0

    def agent_dirs(self, name: str) -> list[Path]:
        directory = self.fake / "agents"
        if not directory.is_dir():
            return []
        if not name:
            return self.all_agent_dirs()
        return sorted(
            (path for path in directory.glob(f"{name}-*") if path.is_dir()),
            key=lambda path: path.stat().st_mtime_ns,
        )

    def agent_dir(self, name: str) -> Path:
        matches = self.agent_dirs(name)
        assert matches, f"expected one agent directory for {name}, found {matches}"
        return matches[-1]

    def start_args(self, name: str) -> str:
        argv = json.loads((self.agent_dir(name) / "argv.json").read_text(encoding="utf-8"))
        return "pi " + " ".join(str(item) for item in argv)

    def run_entry(self, suffix: str) -> Path:
        matches = sorted(self.run_root.rglob(f"w1.{suffix}"))
        assert matches, f"no run directory entry w1.{suffix}"
        return matches[0]


@pytest.fixture
def hd_env(tmp_path: Path) -> Iterator[HdEnv]:
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    fake = root / "fake"
    fake.mkdir()
    cache = root / "cache"
    cache.mkdir()
    agent_dir = root / "pi"
    agent_dir.mkdir()
    repo = root / "work"
    repo.mkdir()
    (repo / "src").mkdir()
    environment = base_environment()
    environment.update(
        {
            "HOME": str(home),
            "XDG_CACHE_HOME": str(cache),
            "XDG_CONFIG_HOME": str(root / "config-home"),
            "PI_CODING_AGENT_DIR": str(agent_dir),
            "HD_CONFIG": str(root / "hd-config.json"),
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": PANE_ID,
            "HERDR_WORKSPACE_ID": WORKSPACE_ID,
            "FAKE_DIR": str(fake),
            "HD": str(SKILL / "hd"),
        }
    )
    env = HdEnv(
        root=root,
        home=home,
        fake=fake,
        cache=cache,
        config_path=root / "hd-config.json",
        repo=repo,
        env=environment,
        hd_path=SKILL / "hd",
    )
    (repo / "src" / "a.txt").write_text("base\n", encoding="utf-8")
    assert env.git("init", "-q").returncode == 0
    assert env.git("add", "src/a.txt").returncode == 0
    committed = env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "maintenance.auto=false",
        "-c",
        "gc.auto=0",
        "commit",
        "-qm",
        "init",
    )
    assert committed.returncode == 0, committed.stderr
    env.write_config(DEFAULT_CONFIG)
    try:
        yield env
    finally:
        _reap_holders(env)


def _reap_holders(env: HdEnv) -> None:
    sessions = env.run_root / "sessions"
    if not sessions.is_dir():
        return
    try:
        from hdlib.pi_rpc import RpcTransport
    except Exception:
        return
    transport = RpcTransport()
    for session_dir in sorted(path for path in sessions.iterdir() if path.is_dir()):
        for role_file in sorted(session_dir.glob("*.role")):
            name = role_file.name[: -len(".role")]
            with contextlib.suppress(Exception):
                transport.stop(session_dir, name)
        for meta_file in sorted(session_dir.glob("*.meta.json")):
            try:
                meta = json.loads(meta_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            for key in ("holder_pid", "pi_pid"):
                pid = meta.get(key)
                if isinstance(pid, int) and pid > 1:
                    try:
                        os.killpg(pid, 9)
                    except Exception:
                        with contextlib.suppress(Exception):
                            os.kill(pid, 9)


def copied_skill(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = shutil.copytree(SKILL, destination, ignore=shutil.ignore_patterns("__pycache__"))
    return Path(created)


@dataclass
class _FakeWorker:
    name: str
    state: WorkerState = "idle"
    ctx: str = ""
    session_file: str | None = None
    generation: int = 1
    blocked_ui: BlockedUi | None = None
    tool: str | None = None


class FakeWaitHandle:
    def __init__(self, transport: FakeTransport, name: str, turn_id: int) -> None:
        self._transport = transport
        self._name = name
        self._turn_id = turn_id
        self.cancelled = False

    def cancel(self) -> None:
        self.cancelled = True
        self._transport.cancelled_handles.append(self._name)

    def wait(self, timeout_s: float | None = None) -> TurnResult | None:
        if self.cancelled:
            return None
        deadline = None if timeout_s is None else time.monotonic() + max(0.0, timeout_s)
        while True:
            result = self._transport._ready_result(self._name, self._turn_id)
            if result is not None:
                return result
            if deadline is not None and time.monotonic() >= deadline:
                return None
            time.sleep(0.01)


class FakeTransport:
    """In-memory WorkerTransport for hdlib unit tests."""

    def __init__(self, session_dir: Path | None = None) -> None:
        self.session_dir = session_dir
        self.workers: dict[str, _FakeWorker] = {}
        self.launches: list[WorkerLaunch] = []
        self.calls: list[list[str]] = []
        self.prompts: list[tuple[str, str]] = []
        self.acks: list[tuple[str, int]] = []
        self.stops: list[str] = []
        self.aborts: list[str] = []
        self.cancelled_handles: list[str] = []
        self.probes: dict[str, Liveness] = {}
        self.ctxs: dict[str, str] = {}
        self.screens: dict[str, str] = {}
        self.peek_texts: dict[str, str] = {}
        self.results: dict[str, list[TurnResult]] = {}
        self.turn_counters: dict[str, int] = {}
        self.generations: dict[str, int] = {}
        self.pending: dict[tuple[str, int], TurnResult] = {}
        self.ready_at: dict[tuple[str, int], float] = {}
        self.stop_error: Exception | None = None
        self.prompt_error: Exception | None = None
        self.prompt_hook: Callable[[str, str, int], TurnResult | None] | None = None
        self.last_texts: dict[str, str] = {}
        self.spawn_error: Exception | None = None
        self._queued_delays: dict[int, float] = {}

    def matching(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls if tuple(call[: len(prefix)]) == prefix]

    def add_worker(
        self,
        name: str,
        *,
        state: WorkerState = "idle",
        ctx: str = "",
        session_file: str | None = None,
        generation: int = 1,
        blocked_ui: BlockedUi | None = None,
    ) -> _FakeWorker:
        if session_file is None and self.session_dir is not None:
            self.session_dir.mkdir(parents=True, exist_ok=True)
            path = self.session_dir / f"{name}.jsonl"
            path.touch(exist_ok=True)
            session_file = str(path)
        worker = _FakeWorker(
            name=name,
            state=state,
            ctx=ctx,
            session_file=session_file,
            generation=generation,
            blocked_ui=blocked_ui,
        )
        self.workers[name] = worker
        self.generations[name] = generation
        if ctx:
            self.ctxs[name] = ctx
        return worker

    def set_state(self, name: str, state: WorkerState) -> None:
        worker = self.workers.setdefault(name, _FakeWorker(name=name))
        worker.state = state

    def set_ctx(self, name: str, ctx: str) -> None:
        self.ctxs[name] = ctx
        if name in self.workers:
            self.workers[name].ctx = ctx

    def set_probe(self, name: str, value: Liveness) -> None:
        self.probes[name] = value

    def queue_result(
        self,
        name: str,
        *,
        text: str = "done\nSTATUS: done",
        status: str = "done",
        error: str | None = None,
        ctx: str = "",
        delay: float = 0.0,
        blocked_ui: BlockedUi | None = None,
    ) -> TurnResult:
        result = TurnResult(
            turn_id=0,
            generation=0,
            status=cast(Any, status),
            text=text,
            error=error,
            ctx=ctx,
            blocked_ui=blocked_ui,
            session_file=None,
        )
        self.results.setdefault(name, []).append(result)
        if delay:
            self._queued_delays[id(result)] = delay
        return result

    def queue_pending(
        self,
        name: str,
        *,
        text: str = "done\nSTATUS: done",
        status: str = "done",
        error: str | None = None,
        ctx: str = "",
        delay: float = 0.0,
        turn_id: int | None = None,
        blocked_ui: BlockedUi | None = None,
    ) -> int:
        worker = self.workers.get(name)
        if worker is None:
            worker = self.add_worker(name)
        resolved_id = turn_id or self.turn_counters.get(name, 0) + 1
        self.turn_counters[name] = max(self.turn_counters.get(name, 0), resolved_id)
        result = TurnResult(
            turn_id=resolved_id,
            generation=worker.generation,
            status=cast(Any, status),
            text=text,
            error=error,
            ctx=ctx,
            blocked_ui=blocked_ui,
            session_file=worker.session_file,
        )
        self.pending[(name, resolved_id)] = result
        if delay:
            self.ready_at[(name, resolved_id)] = time.monotonic() + delay
        self.last_texts[name] = text
        worker.state = "blocked_ui" if status == "blocked_ui" else "working"
        if status == "blocked_ui":
            worker.blocked_ui = blocked_ui
        return resolved_id

    def _ready_result(self, name: str, turn_id: int) -> TurnResult | None:
        key = (name, turn_id)
        result = self.pending.get(key)
        if result is None:
            return None
        ready_at = self.ready_at.get(key, 0.0)
        if time.monotonic() < ready_at:
            return None
        if result.status == "blocked_ui":
            return result
        worker = self.workers.get(name)
        if worker is not None and worker.state == "working":
            worker.state = "idle"
        return result

    # WorkerTransport API
    def spawn(self, launch: WorkerLaunch) -> WorkerStatus:
        self.calls.append(["spawn", launch.name, launch.model])
        self.launches.append(launch)
        if self.spawn_error is not None:
            raise self.spawn_error
        generation = self.generations.get(launch.name, 0) + 1
        self.generations[launch.name] = generation
        if launch.resume_session is not None:
            session_file = str(launch.resume_session)
            Path(session_file).parent.mkdir(parents=True, exist_ok=True)
            Path(session_file).touch(exist_ok=True)
        else:
            launch.session_dir.mkdir(parents=True, exist_ok=True)
            path = launch.session_dir / f"{launch.name}-{generation}-fake.jsonl"
            path.touch(exist_ok=True)
            session_file = str(path)
        worker = _FakeWorker(
            name=launch.name, state="idle", ctx="", session_file=session_file, generation=generation
        )
        self.workers[launch.name] = worker
        self.probes.pop(launch.name, None)
        return self.status(launch.run_dir, launch.name)

    def prompt(self, run_dir: Path, name: str, text: str) -> int:
        self.calls.append(["prompt", name, text])
        if self.prompt_error is not None:
            raise self.prompt_error
        worker = self.workers.get(name)
        if worker is None or self.probe(run_dir, name) == "dead":
            raise HdError(f"no worker {name}")
        turn_id = self.turn_counters.get(name, 0) + 1
        self.turn_counters[name] = turn_id
        self.prompts.append((name, text))
        worker.state = "working"
        if self.prompt_hook is not None:
            hooked = self.prompt_hook(name, text, turn_id)
            if hooked is not None:
                result = TurnResult(
                    turn_id=turn_id,
                    generation=worker.generation,
                    status=hooked.status,
                    text=hooked.text,
                    error=hooked.error,
                    ctx=hooked.ctx,
                    blocked_ui=hooked.blocked_ui,
                    session_file=hooked.session_file or worker.session_file,
                )
                self.pending[(name, turn_id)] = result
                self.last_texts[name] = result.text
                if result.status == "blocked_ui":
                    worker.state = "blocked_ui"
                    worker.blocked_ui = result.blocked_ui
                return turn_id
        queued = self.results.get(name, [])
        template = queued.pop(0) if queued else None
        delay = self._queued_delays.pop(id(template), 0.0) if template is not None else 0.0
        result = TurnResult(
            turn_id=turn_id,
            generation=worker.generation,
            status=template.status if template else "done",
            text=template.text if template else "done\nSTATUS: done",
            error=template.error if template else None,
            ctx=template.ctx if template else "",
            blocked_ui=template.blocked_ui if template else None,
            session_file=(
                template.session_file if template and template.session_file else worker.session_file
            ),
        )
        self.pending[(name, turn_id)] = result
        if delay:
            self.ready_at[(name, turn_id)] = time.monotonic() + delay
        self.last_texts[name] = result.text
        if result.status == "blocked_ui":
            worker.state = "blocked_ui"
            worker.blocked_ui = result.blocked_ui
        return turn_id

    def wait_handle(self, run_dir: Path, name: str, turn_id: int) -> FakeWaitHandle:
        return FakeWaitHandle(self, name, turn_id)

    def ack_turn(self, run_dir: Path, name: str, turn_id: int) -> None:
        self.acks.append((name, turn_id))
        self.pending.pop((name, turn_id), None)
        self.ready_at.pop((name, turn_id), None)

    def probe(self, run_dir: Path, name: str) -> Liveness:
        if name in self.probes:
            return self.probes[name]
        return "alive" if name in self.workers else "dead"

    def status(self, run_dir: Path, name: str) -> WorkerStatus:
        worker = self.workers.get(name)
        liveness = self.probe(run_dir, name)
        if worker is None:
            return WorkerStatus(
                name=name,
                liveness=liveness,
                state="unknown" if liveness == "unknown" else "dead",
                tool=None,
                ctx="",
                session_file=None,
                generation=0,
                blocked_ui=None,
            )
        state_value: WorkerState = worker.state
        if liveness == "dead":
            state_value = "dead"
        elif liveness == "unknown":
            state_value = "unknown"
        return WorkerStatus(
            name=name,
            liveness=liveness,
            state=state_value,
            tool=worker.tool,
            ctx=self.ctxs.get(name, worker.ctx),
            session_file=worker.session_file,
            generation=worker.generation,
            blocked_ui=worker.blocked_ui,
        )

    def peek(self, run_dir: Path, name: str, lines: int) -> str:
        if name in self.peek_texts:
            text = self.peek_texts[name]
        elif name in self.screens:
            text = self.screens[name]
        elif name in self.last_texts:
            text = self.last_texts[name]
        elif name in self.workers:
            text = ""
        else:
            text = ""
        if lines <= 0:
            return ""
        return "\n".join(text.splitlines()[-lines:])

    def abort(self, run_dir: Path, name: str) -> None:
        self.aborts.append(name)
        worker = self.workers.get(name)
        if worker is not None:
            worker.state = "idle"

    def stop(self, run_dir: Path, name: str) -> None:
        self.calls.append(["stop", name])
        if self.stop_error is not None:
            raise self.stop_error
        self.stops.append(name)
        self.workers.pop(name, None)
        if name in self.probes:
            self.probes[name] = "dead"


FakeHerdr = FakeTransport
