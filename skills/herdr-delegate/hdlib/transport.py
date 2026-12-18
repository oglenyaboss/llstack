from __future__ import annotations

import importlib
import json
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, cast

Liveness = Literal["alive", "dead", "unknown"]
WorkerState = Literal["starting", "idle", "working", "blocked_ui", "dead", "unknown"]
TurnStatus = Literal[
    "done", "provider_error", "local_error", "blocked_ui", "cancelled", "worker_exited"
]


@dataclass(frozen=True)
class ProgressTarget:
    env_var: Literal["HC_TERMINAL_ID", "HERDR_WORKSPACE_ID"]
    value: str
    workspace_key: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "env_var": self.env_var,
            "value": self.value,
            "workspace_key": self.workspace_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProgressTarget:
        return cls(
            env_var=cast(Literal["HC_TERMINAL_ID", "HERDR_WORKSPACE_ID"], data["env_var"]),
            value=str(data["value"]),
            workspace_key=str(data["workspace_key"]),
        )


@dataclass(frozen=True)
class ProgressSinkSpec:
    kind: Literal["none", "sheprd", "file_log"]
    run_root: str
    log_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "run_root": self.run_root,
            "log_path": self.log_path,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ProgressSinkSpec:
        raw_log_path = data.get("log_path")
        return cls(
            kind=cast(Literal["none", "sheprd", "file_log"], data["kind"]),
            run_root=str(data["run_root"]),
            log_path=None if raw_log_path is None else str(raw_log_path),
        )


@dataclass(frozen=True)
class WorkerLaunch:
    run_dir: Path
    name: str
    cwd: Path
    model: str
    thinking: str | None
    tools: tuple[str, ...]
    system_prompts: tuple[Path, ...]
    extensions: tuple[Path, ...]
    session_dir: Path
    resume_session: Path | None
    extra_env: tuple[tuple[str, str], ...]
    progress_target: ProgressTarget | None
    progress_sink: ProgressSinkSpec


@dataclass(frozen=True)
class BlockedUi:
    id: str
    method: str
    title: str
    timeout_ms: int | None


@dataclass(frozen=True)
class WorkerStatus:
    name: str
    liveness: Liveness
    state: WorkerState
    tool: str | None
    ctx: str
    session_file: str | None
    generation: int
    blocked_ui: BlockedUi | None
    turn_id: int | None = None


@dataclass(frozen=True)
class TurnResult:
    turn_id: int
    generation: int
    status: TurnStatus
    text: str
    error: str | None
    ctx: str
    blocked_ui: BlockedUi | None
    session_file: str | None
    ended_ts: int | None = None
    compaction_starts: int = 0
    compaction_ends: int = 0
    compaction_errors: int = 0
    auto_retries: int = 0


class WaitHandle(Protocol):
    def wait(self, timeout_s: float | None = None) -> TurnResult | None: ...

    def cancel(self) -> None: ...


class ProgressSink(Protocol):
    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None: ...

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None: ...


class NullProgressSink:
    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        return None

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None:
        return None


class FileLogProgressSink:
    def __init__(self, log_path: Path) -> None:
        self._log_path = log_path

    def _append(self, record: dict[str, Any]) -> None:
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")

    def refresh(
        self,
        target: ProgressTarget | None,
        run_dir: Path,
        name: str,
        status: WorkerStatus | None,
    ) -> None:
        self._append(
            {
                "event": "refresh",
                "target": None if target is None else target.to_dict(),
                "run_dir": str(run_dir),
                "name": name,
                "status": None if status is None else asdict(status),
            }
        )

    def clear_worker(self, target: ProgressTarget | None, run_dir: Path, name: str) -> None:
        self._append(
            {
                "event": "clear_worker",
                "target": None if target is None else target.to_dict(),
                "run_dir": str(run_dir),
                "name": name,
            }
        )


def make_progress_sink(
    spec: ProgressSinkSpec, probe_fn: Callable[[Path, str], Liveness]
) -> ProgressSink:
    if spec.kind == "none":
        return NullProgressSink()
    if spec.kind == "file_log":
        if spec.log_path is None:
            raise ValueError("file_log progress sink requires log_path")
        return FileLogProgressSink(Path(spec.log_path))
    if spec.kind == "sheprd":
        module = importlib.import_module("hdlib.progress")
        return cast(ProgressSink, module.create_sink(spec, probe_fn))
    raise ValueError(f"unknown progress sink kind: {spec.kind}")


class WorkerTransport(Protocol):
    def spawn(self, launch: WorkerLaunch) -> WorkerStatus: ...

    def prompt(self, run_dir: Path, name: str, text: str) -> int: ...

    def wait_handle(self, run_dir: Path, name: str, turn_id: int) -> WaitHandle: ...

    def ack_turn(self, run_dir: Path, name: str, turn_id: int) -> None: ...

    def probe(self, run_dir: Path, name: str) -> Liveness: ...

    def status(self, run_dir: Path, name: str) -> WorkerStatus: ...

    def peek(self, run_dir: Path, name: str, lines: int) -> str: ...

    def abort(self, run_dir: Path, name: str) -> None: ...

    def stop(self, run_dir: Path, name: str) -> None: ...
