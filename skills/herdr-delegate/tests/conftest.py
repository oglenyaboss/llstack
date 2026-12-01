from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import pytest

SKILL = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
PYFAKE = TESTS / "pyfake"
PANE_ID = "test:p0"
WORKSPACE_ID = "w1"
DEFAULT_CONFIG: dict[str, object] = {"default": {"harness": "pi", "model": "prov/m1"}}
REMOVED_PREFIXES = ("HD_", "HERDR_")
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
