from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from . import env as environment
from .errors import HdError

DEFAULT_TIMEOUT_S = 5.0
LAUNCH_WAIT_TIMEOUT_S = 10.0
MAX_PR = 999_999_999
MAX_COUNT = 1_000_000
MAX_PREPARED = 64

PHASE_LABELS = {
    "working": "Working",
    "waiting": "Waiting",
    "verifying": "Verifying",
    "reworking": "Reworking",
    "reviewing": "Reviewing",
    "done": "Done",
    "needs_decision": "Needs decision",
    "blocked": "Blocked",
    "idle": "Idle",
}
ATTENTION_PHASES = frozenset({"needs_decision", "blocked"})
ROUTES = frozenset({"auto", "sheprd", "os"})
SHEPRD_DEFINITE_UNAVAILABLE = frozenset({3, 5})
PROGRESS_SOURCE = "hd-notify"


@dataclass(frozen=True)
class RunResult:
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False


class Runner(Protocol):
    def run(
        self, argv: Sequence[str], *, timeout: float, workspace_id: str | None = None
    ) -> Any: ...

    def launch(self, argv: Sequence[str]) -> Any: ...


class _StaticHandle:
    def __init__(self, returncode: int, reason: str = "") -> None:
        self._returncode = returncode
        self.reason = reason

    @property
    def returncode(self) -> int:
        return self._returncode

    def wait(self, timeout: float | None = None) -> int:
        return self._returncode


class _PopenHandle:
    def __init__(self, process: subprocess.Popen[str], *, wait_timeout_s: float) -> None:
        self._process = process
        self._wait_timeout_s = wait_timeout_s
        self.reason = ""

    @property
    def returncode(self) -> int | None:
        return self._process.returncode

    def wait(self, timeout: float | None = None) -> int:
        limit = self._wait_timeout_s if timeout is None else timeout
        try:
            self._process.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
            return 124
        return int(self._process.returncode or 0)


class SubprocessRunner:
    def __init__(
        self,
        *,
        env: Mapping[str, str] | None = None,
        wait_timeout_s: float = LAUNCH_WAIT_TIMEOUT_S,
    ) -> None:
        self._env = dict(env) if env is not None else None
        self._wait_timeout_s = wait_timeout_s

    def run(
        self, argv: Sequence[str], *, timeout: float, workspace_id: str | None = None
    ) -> RunResult:
        env = self._env
        if workspace_id is not None:
            env = dict(self._env) if self._env is not None else dict(os.environ)
            env["HERDR_WORKSPACE_ID"] = workspace_id
            env.pop("HC_TERMINAL_ID", None)
        try:
            completed = subprocess.run(
                list(argv),
                capture_output=True,
                text=True,
                timeout=timeout,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return RunResult(returncode=None, timed_out=True)
        return RunResult(
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )

    def launch(self, argv: Sequence[str]) -> _PopenHandle:
        process = subprocess.Popen(
            list(argv),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            env=self._env,
        )
        return _PopenHandle(process, wait_timeout_s=self._wait_timeout_s)


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return ""


def _positive_int(value: Any, maximum: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 1 or value > maximum:
        return None
    return int(value)


def _phase_of(snapshot: Mapping[str, Any]) -> str:
    for field in ("phase", "kind"):
        raw = snapshot.get(field)
        if isinstance(raw, str) and raw in PHASE_LABELS:
            return raw
    return ""


def _agent_count(snapshot: Mapping[str, Any]) -> int | None:
    for field in ("active_asks", "asks"):
        raw = snapshot.get(field)
        if isinstance(raw, list):
            valid = [item for item in raw if isinstance(item, str) and item]
            if valid:
                return len(valid) if len(valid) <= MAX_COUNT else MAX_COUNT
            if field == "asks":
                dicts = [item for item in raw if isinstance(item, dict)]
                if dicts:
                    return len(dicts) if len(dicts) <= MAX_COUNT else MAX_COUNT
    return _positive_int(snapshot.get("reviewers"), MAX_COUNT)


def _pr_detail(snapshot: Mapping[str, Any]) -> str:
    pr = _positive_int(snapshot.get("pr"), MAX_PR)
    return f"PR #{pr}" if pr is not None else ""


def _round_detail(snapshot: Mapping[str, Any], phase: str) -> str:
    if phase != "reworking":
        return ""
    asks = snapshot.get("asks")
    if not isinstance(asks, list):
        return ""
    reworking = [ask for ask in asks if isinstance(ask, dict) and ask.get("phase") == "reworking"]
    if len(reworking) != 1:
        return ""
    ask = reworking[0]
    round_no = _positive_int(ask.get("rework_round"), MAX_COUNT)
    limit = _positive_int(ask.get("rework_limit"), MAX_COUNT)
    if round_no is None or limit is None or round_no > limit:
        return ""
    return f"{round_no}/{limit}"


def progress_label(snapshot: Mapping[str, Any]) -> str:
    if not isinstance(snapshot, Mapping):
        return PHASE_LABELS["working"]
    phase = _phase_of(snapshot)
    label = PHASE_LABELS[phase] if phase else PHASE_LABELS["working"]
    round_detail = _round_detail(snapshot, phase)
    if round_detail:
        label = f"{label} · {round_detail}"
    detail = _pr_detail(snapshot)
    if detail:
        label = f"{label} {detail}"
    count = _agent_count(snapshot)
    if count is not None:
        noun = "agent" if count == 1 else "agents"
        label = f"{label} · {count} {noun}"
    return label


def _trusted_project(value: Any) -> str:
    if not isinstance(value, str):
        raise HdError("invalid delivery project")
    text = value.strip()
    if not text:
        return ""
    if len(text) > 64 or any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise HdError("invalid delivery project")
    return text


def _json_value(text: str) -> Any:
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _windows_from(text: str) -> list[Any] | None:
    value = _json_value(text)
    if isinstance(value, list):
        return value
    if isinstance(value, dict) and isinstance(value.get("windows"), list):
        windows: list[Any] = value["windows"]
        return windows
    return None


def _signal_of(snapshot: Mapping[str, Any]) -> tuple[str, str] | None:
    phase = _phase_of(snapshot)
    if phase in ATTENTION_PHASES:
        return "request", PHASE_LABELS[phase]
    if phase == "done":
        return "done", PHASE_LABELS["done"]
    return None


def _prep_key(snapshot: Mapping[str, Any]) -> tuple[str, int, int] | None:
    session = snapshot.get("session")
    generation = snapshot.get("generation")
    revision = snapshot.get("revision")
    if not isinstance(session, str) or not session:
        return None
    if isinstance(generation, bool) or not isinstance(generation, int):
        return None
    if isinstance(revision, bool) or not isinstance(revision, int):
        return None
    return (session, int(generation), int(revision))


class DeliveryAdapter:
    def __init__(
        self,
        *,
        enabled: bool = False,
        route: str = "auto",
        project: str = "",
        runner: Runner | None = None,
        env: Mapping[str, str] | None = None,
        platform: str | None = None,
        plain_omarchy: bool = False,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        launch_wait_timeout_s: float = LAUNCH_WAIT_TIMEOUT_S,
    ) -> None:
        normalized_route = route.strip().lower() if isinstance(route, str) else ""
        if normalized_route not in ROUTES:
            raise HdError("invalid delivery route")
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(float(timeout_s))
            or float(timeout_s) <= 0
            or float(timeout_s) > 60
        ):
            raise HdError("invalid delivery timeout")
        if (
            isinstance(launch_wait_timeout_s, bool)
            or not isinstance(launch_wait_timeout_s, (int, float))
            or not math.isfinite(float(launch_wait_timeout_s))
            or float(launch_wait_timeout_s) <= 0
        ):
            raise HdError("invalid delivery timeout")
        self._enabled = bool(enabled)
        self._route = normalized_route
        self._project = _trusted_project(project)
        self._env = dict(env) if env is not None else None
        self._platform = (platform or sys.platform).lower()
        self._plain_omarchy = bool(plain_omarchy)
        self._omarchy_helper = str(Path(__file__).with_name("omarchy.py").resolve())
        self._timeout_s = float(timeout_s)
        self._runner: Runner = (
            runner
            if runner is not None
            else SubprocessRunner(env=self._env, wait_timeout_s=float(launch_wait_timeout_s))
        )
        self._lock = threading.Lock()
        self._prepared: dict[tuple[str, int, int], str] = {}

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def route(self) -> str:
        return self._route

    @property
    def project(self) -> str:
        return self._project

    def _muted(self) -> bool:
        return environment.notify_muted(self._env)

    def _linux(self) -> bool:
        return self._platform.startswith("linux")

    def _inactive_reason(self) -> str | None:
        if not self._enabled:
            return "disabled"
        if self._muted():
            return "muted"
        if not self._linux():
            return "unsupported_platform"
        return None

    def _discard_prepared(self, key: tuple[str, int, int] | None) -> None:
        if key is None:
            return
        with self._lock:
            self._prepared.pop(key, None)

    def _run(self, argv: Sequence[str], *, workspace_id: str | None = None) -> RunResult:
        raw = self._runner.run(list(argv), timeout=self._timeout_s, workspace_id=workspace_id)
        if isinstance(raw, RunResult):
            return raw
        returncode = getattr(raw, "returncode", None)
        if isinstance(returncode, bool) or not isinstance(returncode, int):
            returncode = None
        return RunResult(
            returncode=returncode,
            stdout=_as_text(getattr(raw, "stdout", "")),
            stderr=_as_text(getattr(raw, "stderr", "")),
            timed_out=bool(getattr(raw, "timed_out", False)),
        )

    def _launch(self, argv: Sequence[str]) -> Any:
        raw = self._runner.launch(list(argv))
        if raw is None:
            return _StaticHandle(1, "launch_failed")
        if isinstance(raw, int) and not isinstance(raw, bool):
            return _StaticHandle(raw)
        if callable(getattr(raw, "wait", None)):
            return raw
        returncode = getattr(raw, "returncode", None)
        if isinstance(returncode, int) and not isinstance(returncode, bool):
            return _StaticHandle(returncode)
        return _StaticHandle(1, "launch_failed")

    def _body(self, state: str, snapshot: Mapping[str, Any]) -> str:
        parts = [part for part in (self._project, state, _pr_detail(snapshot)) if part]
        return " · ".join(parts)

    def _os_argv(self, snapshot: Mapping[str, Any], state: str, request: bool) -> list[str]:
        urgency = "critical" if request else "normal"
        return [
            "notify-send",
            "-a",
            "hd",
            "-u",
            urgency,
            state,
            self._body(state, snapshot),
        ]

    def _route_outcome(self, workspace_id: str) -> str:
        try:
            result = self._run(
                ["sheprd", "worktree", "status", "--json"], workspace_id=workspace_id
            )
        except Exception:
            raise HdError("focus probe ambiguous") from None
        if result.timed_out:
            raise HdError("focus probe ambiguous")
        if result.returncode in SHEPRD_DEFINITE_UNAVAILABLE:
            if self._route == "sheprd":
                return "unavailable"
            return "os"
        if result.returncode != 0:
            raise HdError("focus probe ambiguous")
        payload = _json_value(result.stdout)
        if not isinstance(payload, dict):
            raise HdError("focus probe ambiguous")
        muted = payload.get("muted")
        host_muted = payload.get("host_muted")
        if not isinstance(muted, bool) or not isinstance(host_muted, bool):
            raise HdError("focus probe ambiguous")
        if muted or host_muted:
            return "muted"
        return "os" if self._route == "os" else "sheprd"

    def _probe_run(self, argv: Sequence[str]) -> RunResult:
        try:
            result = self._run(argv)
        except Exception:
            raise HdError("focus probe ambiguous") from None
        if result.timed_out or result.returncode != 0:
            raise HdError("focus probe ambiguous")
        return result

    def _focused(self, session: str) -> tuple[bool, str]:
        pane_result = self._probe_run(["herdr", "pane", "list"])
        pane_payload = _json_value(pane_result.stdout)
        panes: Any = None
        if isinstance(pane_payload, dict) and isinstance(pane_payload.get("result"), dict):
            panes = pane_payload["result"].get("panes")
        if not isinstance(panes, list):
            raise HdError("focus probe ambiguous")
        matches = [
            pane for pane in panes if isinstance(pane, dict) and pane.get("pane_id") == session
        ]
        if len(matches) != 1:
            raise HdError("focus probe ambiguous")
        pane = matches[0]
        pane_focused = pane.get("focused")
        if not isinstance(pane_focused, bool):
            raise HdError("focus probe ambiguous")
        workspace_id = pane.get("workspace_id")
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise HdError("focus probe ambiguous")
        if not pane_focused:
            return (False, workspace_id)
        focused_count = sum(
            1 for item in panes if isinstance(item, dict) and item.get("focused") is True
        )
        if focused_count != 1:
            raise HdError("focus probe ambiguous")
        workspace_result = self._probe_run(["herdr", "workspace", "list"])
        workspace_payload = _json_value(workspace_result.stdout)
        workspaces: Any = None
        if isinstance(workspace_payload, dict) and isinstance(
            workspace_payload.get("result"), dict
        ):
            workspaces = workspace_payload["result"].get("workspaces")
        if not isinstance(workspaces, list):
            raise HdError("focus probe ambiguous")
        focused_workspaces = [
            item.get("workspace_id")
            for item in workspaces
            if isinstance(item, dict) and item.get("focused") is True
        ]
        if focused_workspaces != [workspace_id]:
            raise HdError("focus probe ambiguous")
        try:
            window_result = self._run(["sheprd", "window", "list", "--json"])
        except Exception:
            raise HdError("focus probe ambiguous") from None
        if window_result.timed_out:
            raise HdError("focus probe ambiguous")
        if window_result.returncode in SHEPRD_DEFINITE_UNAVAILABLE:
            return (False, workspace_id)
        if window_result.returncode != 0:
            raise HdError("focus probe ambiguous")
        windows = _windows_from(window_result.stdout)
        if windows is None:
            raise HdError("focus probe ambiguous")
        active: list[Any] = []
        for window in windows:
            if not isinstance(window, dict):
                raise HdError("focus probe ambiguous")
            flag = window.get("active")
            if not isinstance(flag, bool):
                raise HdError("focus probe ambiguous")
            if flag:
                active.append(window)
        if not active:
            return (False, workspace_id)
        if len(active) != 1:
            raise HdError("focus probe ambiguous")
        active_workspace = active[0].get("workspace")
        if not isinstance(active_workspace, str) or not active_workspace:
            raise HdError("focus probe ambiguous")
        return (active_workspace == workspace_id, workspace_id)

    def focus_probe(self, snapshot: Mapping[str, Any]) -> bool:
        key = _prep_key(snapshot) if isinstance(snapshot, Mapping) else None
        if not isinstance(snapshot, Mapping):
            raise HdError("focus probe ambiguous")
        if self._inactive_reason() is not None:
            self._discard_prepared(key)
            return False
        session = snapshot.get("session")
        if (
            not isinstance(session, str)
            or not session
            or len(session) > 128
            or session.strip() != session
            or any(ord(char) < 32 or ord(char) == 127 for char in session)
        ):
            self._discard_prepared(key)
            raise HdError("focus probe ambiguous")
        try:
            resolved_env = environment.environment(self._env)
            if (
                "HD_PI_FOOT_FOCUS" in resolved_env
                and resolved_env.get("HERDR_ENV") != "1"
                and not environment.pane_id(self._env)
            ):
                hint = resolved_env.get("HD_PI_FOOT_FOCUS")
                if hint == "focused":
                    focused = True
                    outcome = "os"
                elif hint == "away":
                    focused = False
                    if self._route == "sheprd":
                        outcome = "unavailable"
                    elif self._plain_omarchy:
                        outcome = "omarchy"
                    else:
                        outcome = "os"
                else:
                    raise HdError("focus probe ambiguous")
            else:
                focused, workspace_id = self._focused(session)
                outcome = self._route_outcome(workspace_id)
        except HdError:
            self._discard_prepared(key)
            raise
        if focused:
            self._discard_prepared(key)
            return True
        if key is not None:
            with self._lock:
                stale = [
                    known for known in self._prepared if known[0] == key[0] and known[2] < key[2]
                ]
                for known in stale:
                    del self._prepared[known]
                if key not in self._prepared and len(self._prepared) >= MAX_PREPARED:
                    raise HdError("delivery preparation capacity exceeded")
                self._prepared[key] = outcome
        return focused

    def publish(self, snapshot: Mapping[str, Any]) -> Any:
        if not isinstance(snapshot, Mapping):
            return _StaticHandle(1, "invalid_snapshot")
        inactive = self._inactive_reason()
        if inactive is not None:
            return _StaticHandle(1, inactive)
        signal = _signal_of(snapshot)
        if signal is None:
            return _StaticHandle(1, "not_return")
        kind, state = signal
        request = kind == "request"
        key = _prep_key(snapshot)
        if key is None:
            return _StaticHandle(1, "not_prepared")
        with self._lock:
            outcome = self._prepared.pop(key, None)
        if outcome is None:
            return _StaticHandle(1, "not_prepared")
        if outcome == "muted":
            return _StaticHandle(1, "muted")
        if outcome == "unavailable":
            return _StaticHandle(1, "sheprd_unavailable")
        if outcome == "omarchy":
            argv = [
                sys.executable,
                "-I",
                self._omarchy_helper,
                *self._os_argv(snapshot, state, request),
            ]
        elif outcome == "os":
            argv = self._os_argv(snapshot, state, request)
        else:
            argv = [
                "herdr",
                "notification",
                "show",
                state,
                "--body",
                self._body(state, snapshot),
                "--sound",
                kind,
            ]
        try:
            return self._launch(argv)
        except Exception:
            return _StaticHandle(1, "launch_failed")

    def publish_progress(self, snapshot: Mapping[str, Any]) -> Any:
        if not isinstance(snapshot, Mapping):
            return _StaticHandle(1, "invalid_snapshot")
        inactive = self._inactive_reason()
        if inactive is not None:
            return _StaticHandle(1, inactive)
        pane = environment.pane_id(self._env)
        if not pane:
            return _StaticHandle(1, "missing_pane")
        prefix = [
            "herdr",
            "pane",
            "report-metadata",
            pane,
            "--source",
            PROGRESS_SOURCE,
        ]
        if _phase_of(snapshot) == "idle":
            argv = [*prefix, "--clear-title"]
        else:
            argv = [*prefix, "--title", progress_label(snapshot)]
        try:
            return self._launch(argv)
        except Exception:
            return _StaticHandle(1, "launch_failed")


def create_delivery_adapter(
    *,
    env: Mapping[str, str] | None = None,
) -> DeliveryAdapter:
    return DeliveryAdapter(env=env)
