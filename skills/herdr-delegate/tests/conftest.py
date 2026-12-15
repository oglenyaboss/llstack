from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL))
TESTS = Path(__file__).resolve().parent
PYFAKE = TESTS / "pyfake"
PANE_ID = "test:p0"
WORKSPACE_ID = "w1"
PROC = Path("/proc")
DEAD_PROCESS_STATES = frozenset({"Z", "X", "x"})
DEFAULT_CONFIG: dict[str, object] = {"default": {"harness": "pi", "model": "prov/m1"}}
REMOVED_PREFIXES = ("HD_", "HERDR_", "ZCODE_")
REMOVED_NAMES = (
    "FAKE_DIR",
    "FAKE_SHELL_PID",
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


def turn(session: str, text: str, stop: str = "stop", error: str = "") -> None:
    message = {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
        "stopReason": stop,
    }
    if error:
        message["errorMessage"] = error
    with open(session, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"type": "message", "message": message}) + "\n")


def payload_path(name: str) -> str:
    path = Path(os.environ["FAKE_DIR"]) / "agents" / name / "last-prompt"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    values = [
        line[len("OUTPUT_FILE: "):]
        for line in text.splitlines()
        if line.startswith("OUTPUT_FILE: ")
    ]
    return values[-1] if values else ""


def write_payload(name: str, text: str = "payload\n") -> None:
    path = payload_path(name)
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")


def zstate(name: str = "w1") -> Path:
    return state_file(f"{name}.zcode")


def event(state: Path, record: dict) -> None:
    with open(Path(state) / "events.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def log(state: Path, record: dict) -> None:
    directory = Path(state) / "log"
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "zcode-test.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(record) + "\n")


def report(pane: str, pane_state: str) -> None:
    subprocess.run(
        [
            "herdr",
            "pane",
            "report-agent",
            "--source",
            "llstack:zcode",
            "--agent",
            "zcode",
            "--state",
            pane_state,
            pane,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )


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
        return self.run_root / PANE_ID.replace(":", "_")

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

    def herdr(
        self,
        *args: str,
        cwd: Path | None = None,
        env: Mapping[str, str | None] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(PYFAKE / "herdr"), *args],
            cwd=str(cwd or self.repo),
            env=self.child_env(env),
            capture_output=True,
            text=True,
        )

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
        return sum(
            1
            for call in self.calls_matching("agent", "prompt")
            if len(call) > 2 and (not name or call[2].startswith(name))
        )

    def single_agent_dir(self) -> Path:
        directory = self.fake / "agents"
        assert directory.is_dir(), "fake herdr has no agents"
        found = sorted(path for path in directory.iterdir() if path.is_dir())
        assert len(found) == 1, f"expected one agent, found {found}"
        return found[0]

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
        log = self.fake / "calls.log"
        if not log.is_file():
            return []
        return [line.split("\t") for line in log.read_text(encoding="utf-8").splitlines()]

    def calls_matching(self, *prefix: str) -> list[list[str]]:
        return [call for call in self.calls() if tuple(call[: len(prefix)]) == prefix]

    def pane_calls(self) -> int:
        return sum(
            1
            for call in self.calls()
            if tuple(call[:2]) in (("pane", "split"), ("pane", "run"), ("tab", "create"))
        )

    def agent_dirs(self, name: str) -> list[Path]:
        directory = self.fake / "agents"
        if not directory.is_dir():
            return []
        return sorted(path for path in directory.glob(f"{name}-*") if path.is_dir())

    def agent_dir(self, name: str) -> Path:
        matches = self.agent_dirs(name)
        assert len(matches) == 1, f"expected one agent directory for {name}, found {matches}"
        return matches[0]

    def start_args(self, name: str) -> str:
        return (self.agent_dir(name) / "start.args").read_text(encoding="utf-8")

    def run_entry(self, suffix: str) -> Path:
        matches = sorted(self.run_root.rglob(f"w1.{suffix}"))
        assert matches, f"no run directory entry w1.{suffix}"
        return matches[0]


@pytest.fixture
def hd_env(tmp_path: Path) -> HdEnv:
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
            "FAKE_SHELL_PID": str(os.getpid()),
            "HD": str(SKILL / "hd"),
            "HD_NOTIFY": "off",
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
        "commit",
        "-qm",
        "init",
    )
    assert committed.returncode == 0, committed.stderr
    env.write_config(DEFAULT_CONFIG)
    return env


def copied_skill(destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    created = shutil.copytree(SKILL, destination, ignore=shutil.ignore_patterns("__pycache__"))
    return Path(created)
