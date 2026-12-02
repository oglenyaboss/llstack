from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from types import TracebackType
from typing import Any, Protocol

from .errors import HdError

GIT = "git"
CANCEL_TIMEOUT_S = 5.0


def _git_env(index_file: Path | None) -> dict[str, str]:
    environment = dict(os.environ)
    if index_file is not None:
        environment["GIT_INDEX_FILE"] = str(index_file)
    return environment


def _git(
    index_file: Path | None, directory: str | Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [GIT, "-C", str(directory), *args],
        capture_output=True,
        text=True,
        env=_git_env(index_file),
    )


def git_toplevel(directory: str | Path) -> Path | None:
    completed = _git(None, directory, "rev-parse", "--show-toplevel")
    top = completed.stdout.strip()
    if completed.returncode != 0 or not top:
        return None
    return Path(top)


def tree_root(directory: str | Path) -> Path:
    top = git_toplevel(directory)
    return Path(directory) if top is None else top


def _index_path(directory: str | Path) -> Path | None:
    completed = _git(None, directory, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    return Path(raw) if raw else None


def snapshot_tree(directory: str | Path) -> str:
    if _git(None, directory, "rev-parse", "--git-dir").returncode != 0:
        return ""
    with tempfile.TemporaryDirectory(prefix="hd-snapshot-") as temporary:
        index_file = Path(temporary) / "index"
        real_index = _index_path(directory)
        if real_index is not None and real_index.is_file():
            shutil.copy2(real_index, index_file)
        added = _git(index_file, directory, "add", "-A")
        if added.returncode != 0:
            raise HdError(f"git add -A failed in {directory}: {added.stderr.strip()}")
        written = _git(index_file, directory, "write-tree")
        if written.returncode != 0:
            raise HdError(f"git write-tree failed in {directory}: {written.stderr.strip()}")
        return written.stdout.strip()


def json_field(completed: subprocess.CompletedProcess[str], *keys: str) -> Any:
    if completed.returncode != 0:
        return None
    try:
        value: Any = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


class AgentWaitHandle:
    def __init__(self, process: subprocess.Popen[str], *, process_group: bool = False) -> None:
        self._process = process
        self._process_group = process_group

    def poll(self) -> int | None:
        return self._process.poll()

    def wait(self, timeout: float | None = None) -> int:
        self._process.communicate(timeout=timeout)
        return self._process.returncode

    def _signal(self, signum: int) -> None:
        if self._process.poll() is not None:
            return
        if self._process_group:
            try:
                os.killpg(self._process.pid, signum)
                return
            except ProcessLookupError:
                return
            except PermissionError:
                pass
        with contextlib.suppress(ProcessLookupError):
            self._process.send_signal(signum)

    def terminate(self) -> None:
        self._signal(signal.SIGTERM)

    def kill(self) -> None:
        self._signal(signal.SIGKILL)

    def cancel(self, grace_s: float = CANCEL_TIMEOUT_S) -> None:
        if self._process.poll() is not None:
            self._process.communicate()
            return
        self.terminate()
        try:
            self._process.communicate(timeout=grace_s)
        except subprocess.TimeoutExpired:
            self.kill()
            self._process.communicate()

    def __enter__(self) -> AgentWaitHandle:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.cancel()


class HerdrClient(Protocol):
    def run(self, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]: ...

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def agent_start(
        self,
        target: str,
        *,
        kind: str,
        pane: str,
        command: Sequence[str],
        timeout_ms: int = 60000,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...

    def agent_prompt(
        self,
        target: str,
        message: str,
        *,
        wait: bool = False,
        until: Sequence[str] | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...

    def agent_wait(
        self, target: str, *, timeout_ms: int | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def agent_wait_handle(
        self, target: str, *, timeout_ms: int | None = None
    ) -> AgentWaitHandle: ...

    def agent_read(
        self,
        target: str,
        *,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...

    def agent_rename(
        self, target: str, new_target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_process_info(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_split(
        self,
        anchor: str,
        *,
        direction: str,
        cwd: str,
        env: Mapping[str, str] | None = None,
        no_focus: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_list(
        self, workspace: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_read(
        self, pane: str, *, source: str = "visible", timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_run(
        self, pane: str, command: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_wait_output(
        self,
        pane: str,
        *,
        match: str | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_send_text(
        self, pane: str, text: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_send_keys(
        self, pane: str, *keys: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_report_agent(
        self, pane: str, *, source: str, agent: str, state: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_release_agent(
        self, pane: str, *, source: str, agent: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def tab_create(
        self,
        workspace: str,
        *,
        cwd: str,
        label: str,
        env: Mapping[str, str] | None = None,
        no_focus: bool = True,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]: ...

    def tab_get(
        self, tab: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...

    def workspace_list(
        self, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]: ...


class SubprocessHerdr:
    def __init__(self, executable: str = "herdr", *, env: Mapping[str, str] | None = None) -> None:
        self._executable = executable
        self._env = dict(env) if env is not None else None

    def run(self, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [self._executable, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=self._env,
        )

    def _wait_args(self, target: str, timeout_ms: int | None) -> list[str]:
        args = ["agent", "wait", target]
        if timeout_ms is not None:
            args += ["--timeout", str(timeout_ms)]
        return args

    def agent_get(
        self, target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("agent", "get", target, timeout=timeout)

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
        return self.run(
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
            timeout=timeout,
        )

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
        args = ["agent", "prompt", target, message]
        if wait:
            args.append("--wait")
        for value in until or ():
            args += ["--until", value]
        if timeout_ms is not None:
            args += ["--timeout", str(timeout_ms)]
        return self.run(*args, timeout=timeout)

    def agent_wait(
        self, target: str, *, timeout_ms: int | None = None, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run(*self._wait_args(target, timeout_ms), timeout=timeout)

    def agent_wait_handle(self, target: str, *, timeout_ms: int | None = None) -> AgentWaitHandle:
        process = subprocess.Popen(
            [self._executable, *self._wait_args(target, timeout_ms)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=self._env,
            start_new_session=True,
        )
        return AgentWaitHandle(process, process_group=True)

    def agent_read(
        self,
        target: str,
        *,
        source: str = "recent-unwrapped",
        lines: int = 40,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return self.run(
            "agent", "read", target, "--source", source, "--lines", str(lines), timeout=timeout
        )

    def agent_rename(
        self, target: str, new_target: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("agent", "rename", target, new_target, timeout=timeout)

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "get", pane, timeout=timeout)

    def pane_process_info(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "process-info", "--pane", pane, timeout=timeout)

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
        for key, value in sorted((env or {}).items()):
            args += ["--env", f"{key}={value}"]
        if no_focus:
            args.append("--no-focus")
        return self.run(*args, timeout=timeout)

    def pane_list(
        self, workspace: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "list", "--workspace", workspace, timeout=timeout)

    def pane_read(
        self, pane: str, *, source: str = "visible", timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "read", pane, "--source", source, timeout=timeout)

    def pane_run(
        self, pane: str, command: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "run", pane, command, timeout=timeout)

    def pane_wait_output(
        self,
        pane: str,
        *,
        match: str | None = None,
        timeout_ms: int | None = None,
        timeout: float | None = None,
    ) -> subprocess.CompletedProcess[str]:
        args = ["pane", "wait-output", pane]
        if match is not None:
            args += ["--match", match]
        if timeout_ms is not None:
            args += ["--timeout", str(timeout_ms)]
        return self.run(*args, timeout=timeout)

    def pane_send_text(
        self, pane: str, text: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "send-text", pane, text, timeout=timeout)

    def pane_send_keys(
        self, pane: str, *keys: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "send-keys", pane, *keys, timeout=timeout)

    def pane_report_agent(
        self, pane: str, *, source: str, agent: str, state: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run(
            "pane",
            "report-agent",
            "--source",
            source,
            "--agent",
            agent,
            "--state",
            state,
            pane,
            timeout=timeout,
        )

    def pane_release_agent(
        self, pane: str, *, source: str, agent: str, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run(
            "pane", "release-agent", "--source", source, "--agent", agent, pane, timeout=timeout
        )

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("pane", "close", pane, timeout=timeout)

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
        for key, value in sorted((env or {}).items()):
            args += ["--env", f"{key}={value}"]
        if no_focus:
            args.append("--no-focus")
        return self.run(*args, timeout=timeout)

    def tab_get(
        self, tab: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run("tab", "get", tab, timeout=timeout)

    def workspace_list(self, *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        return self.run("workspace", "list", timeout=timeout)
