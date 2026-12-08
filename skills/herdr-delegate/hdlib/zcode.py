from __future__ import annotations

import contextlib
import copy
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import config, inspect, reply, state
from . import env as environment
from .errors import HdError
from .herdr import HerdrClient, SubprocessHerdr, json_field
from .zcode_iface import PlacePane, RecordSpawn

NAME_PATTERN = re.compile(r"[a-z][a-z0-9_-]*")
PID_PATTERN = re.compile(r"[0-9]+")
HOOK_TIMEOUT_MS = 5000
HOOK_EVENTS = (
    "SessionStart",
    "UserPromptSubmit",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "PostToolUseFailure",
    "Stop",
)
PROVIDER_ERROR = (
    "invalid ZCode personal provider config: need a default model and a directly"
    " configured API-key provider"
)
PROVIDER_MISSING = "configure ZCode first: missing personal provider config"
NAME_ERROR = (
    "zcode agent name must be 1-27 lowercase letters, digits, underscores or hyphens,"
    " starting with a letter"
)
REPORT_SOURCE = "llstack:zcode"
REPORT_AGENT = "zcode"
POLL_CEILING_S = 0.1
MIN_PROBE_S = 0.01
READY_TIMEOUT_MS = 60000


def _state_dir(name: str) -> Path:
    return environment.run_dir() / f"{name}.zcode"


def _hook_path() -> Path:
    return environment.skill_dir() / "hdlib" / "zcode_hook.py"


def _launcher_path() -> Path:
    return environment.skill_dir() / "hdlib" / "zcode_launch.py"


def _provider_source() -> Path:
    configured = os.environ.get("ZCODE_PERSONAL_PROVIDER_CONFIG_FILE")
    if configured:
        return Path(configured)
    base = os.environ.get("ZCODE_DATA_BASE_DIR")
    home = Path(base) if base else environment.home()
    return home / ".zcode" / "v2" / "provider_config.json"


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return ""


def _read_optional(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return None


def _write_exact(path: Path, value: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(value)
    os.chmod(path, 0o600)


def _write_private(path: Path, value: str) -> None:
    _write_exact(path, value + "\n")


def _private(path: Path, value: str, message: str) -> None:
    try:
        _write_private(path, value)
    except OSError:
        raise HdError(message) from None


def _private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _records(path: Path, offset: int = 0) -> list[dict[str, Any]]:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    found: list[dict[str, Any]] = []
    for line in lines[offset:]:
        if not line.strip():
            continue
        try:
            value: Any = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            found.append({str(key): item for key, item in value.items()})
    return found


def _trimmed(value: object) -> bool:
    return isinstance(value, str) and value.strip() != ""


def _object(value: object) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()}


def _selection(document: Mapping[str, Any]) -> dict[str, Any]:
    block = _object(document.get("config")) or {}
    return _object(block.get("defaultModelSelection")) or {}


def _resolved_model(document: Mapping[str, Any]) -> str:
    selection = _selection(document)
    provider = selection.get("providerId")
    identifier = selection.get("modelId")
    if not isinstance(provider, str) or not isinstance(identifier, str):
        return ""
    return f"{provider}/{identifier}"


def _resolved_thinking(document: Mapping[str, Any]) -> str:
    options = _object(_selection(document).get("options")) or {}
    level = options.get("reasoningLevel")
    return level if isinstance(level, str) else ""


def _options(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {str(key): item for key, item in value.items()}


def _strict_options(selection: Mapping[str, Any]) -> dict[str, Any]:
    options = selection.get("options")
    if options is not None and not isinstance(options, dict):
        raise HdError(PROVIDER_ERROR)
    return _options(options)


def render_provider(document: Mapping[str, Any], model: str, thinking: str) -> dict[str, Any]:
    if document.get("schemaVersion") != 1:
        raise HdError(PROVIDER_ERROR)
    if not isinstance(document.get("config"), dict):
        raise HdError(PROVIDER_ERROR)
    provider, _, model_id = model.partition("/")
    rendered = copy.deepcopy(dict(document))
    block = _object(rendered.get("config")) or {}
    selection = _object(block.get("defaultModelSelection")) or {}
    same_model = selection.get("providerId") == provider and selection.get("modelId") == model_id
    if provider:
        updated: dict[str, Any] = {"providerId": provider, "modelId": model_id}
        if thinking:
            options = _options(selection.get("options")) if same_model else {}
            options["reasoningLevel"] = thinking
            updated["options"] = options
        elif same_model and isinstance(selection.get("options"), dict):
            updated["options"] = _options(selection.get("options"))
        selection = updated
    elif thinking:
        options = _strict_options(selection)
        options["reasoningLevel"] = thinking
        selection["options"] = options
    if provider or thinking:
        block["defaultModelSelection"] = selection
    rendered["config"] = block
    selected = selection.get("providerId")
    identifier = selection.get("modelId")
    if not isinstance(selected, str) or not selected:
        raise HdError(PROVIDER_ERROR)
    if not isinstance(identifier, str) or not identifier:
        raise HdError(PROVIDER_ERROR)
    rules = _object(block.get("providerConfigRules")) or {}
    provider_rules = rules.get("providerRules")
    if not isinstance(provider_rules, list):
        raise HdError(PROVIDER_ERROR)
    for rule in provider_rules:
        rule_object = _object(rule)
        if rule_object is None or rule_object.get("providerId") != selected:
            continue
        rule_config = _object(rule_object.get("config")) or {}
        access = _object(rule_config.get("access")) or {}
        api = _object(rule_config.get("api")) or {}
        if access.get("type") != "api-key":
            continue
        if not _trimmed(access.get("apiKey")):
            continue
        if not _trimmed(api.get("baseUrl")):
            continue
        return rendered
    raise HdError(PROVIDER_ERROR)


def _validate_name(name: str) -> None:
    if not NAME_PATTERN.fullmatch(name) or len(name) > 27:
        raise HdError(NAME_ERROR)


def _valid_model(model: str) -> bool:
    if not model:
        return True
    if "/" not in model or model.startswith("/") or model.endswith("/"):
        return False
    return not model.split("/", 1)[1].startswith("/")


def _resolve_bin() -> Path:
    found = shutil.which("zcode")
    if not found:
        raise HdError("zcode is not on PATH")
    binary = Path(found).resolve()
    if not os.access(binary, os.X_OK):
        raise HdError(f"zcode is not executable: {binary}")
    return binary


def _disallowed(role: str) -> str:
    if role in ("scout", "reviewer", "advisor"):
        return "Agent Task AskUserQuestion EnterPlanMode ExitPlanMode ApplyPatch"
    if role == "researcher":
        return "Agent Task AskUserQuestion EnterPlanMode ExitPlanMode Bash Edit ApplyPatch"
    return "Agent Task AskUserQuestion EnterPlanMode ExitPlanMode"


def _find_prompt(events: Path, request: str, offset: int) -> tuple[str, str] | None:
    for record in _records(events, offset):
        if record.get("hookEventName") != "UserPromptSubmit":
            continue
        session = record.get("sessionId")
        turn = record.get("turnId")
        prompt = record.get("prompt")
        if not isinstance(session, str) or not isinstance(turn, str):
            continue
        if isinstance(prompt, str) and request in prompt:
            return (session, turn)
    return None


def _stop_text(events: Path, session: str, turn: str) -> str:
    text: object = None
    for record in _records(events):
        if record.get("hookEventName") != "Stop":
            continue
        if record.get("sessionId") != session or record.get("turnId") != turn:
            continue
        text = record.get("responseText")
    return text if isinstance(text, str) else ""


def _stop_timestamp(events: Path, session: str, turn: str) -> int | None:
    stamp: int | None = None
    for record in _records(events):
        if record.get("hookEventName") != "Stop":
            continue
        if record.get("sessionId") != session or record.get("turnId") != turn:
            continue
        stamp = reply.parse_timestamp(record.get("timestamp"))
    return stamp


def _log_outcome(log_dir: Path, session: str, turn: str) -> str:
    cancelled = False
    failed = False
    completed = False
    if log_dir.is_dir():
        for file in sorted(log_dir.glob("*.jsonl")):
            for record in _records(file):
                if record.get("sessionId") != session or record.get("turnId") != turn:
                    continue
                event = record.get("event")
                if event == "turn.failed":
                    failed = True
                    if record.get("status") == "cancelled":
                        cancelled = True
                elif event == "turn.completed":
                    completed = True
    if cancelled:
        return "cancelled"
    if failed:
        return "failed"
    if completed:
        return "completed"
    return ""


def _session_id(events: Path) -> str:
    found = ""
    for record in _records(events):
        value = record.get("sessionId")
        if isinstance(value, str):
            found = value
    return found


class ZCodeExecutor:
    def __init__(self, client: HerdrClient | None = None) -> None:
        self._client = client

    @property
    def client(self) -> HerdrClient:
        if self._client is None:
            self._client = SubprocessHerdr()
        return self._client

    def validate_model(self, model: str) -> bool:
        return _valid_model(model)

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
        place: PlacePane,
        record: RecordSpawn,
    ) -> str:
        _validate_name(name)
        binary = _resolve_bin()
        role_file = environment.skill_dir() / "roles" / f"{role}.md"
        if not role_file.is_file():
            raise HdError(f"no role file: {role_file}")
        config.role_tools(role)
        launcher = _launcher_path()
        if not launcher.is_file():
            raise HdError(f"missing ZCode launcher: {launcher}")
        if session:
            raise HdError("zcode sessions are not imported with --session; use hd resume")
        if not _valid_model(model):
            raise HdError("zcode model must be providerId/modelId")
        document = _provider_document(model, thinking)
        resolved_model = _resolved_model(document)
        resolved_thinking = _resolved_thinking(document)
        directive = _state_dir(name)
        profile = directive / "home"
        existing = _read(directive / "pane")
        if existing and self._pane_alive(existing):
            raise HdError(f"{name} already exists; stop it first")
        try:
            if directive.exists():
                shutil.rmtree(directive)
        except OSError:
            raise HdError("could not reset the ZCode state") from None
        for directory in (
            profile / ".zcode" / "v2",
            profile / ".zcode" / "cli",
            directive / "db",
            directive / "storage",
            directive / "log",
            directive / "requests",
        ):
            _private_dir(directory)
        for directory in (
            directive,
            profile,
            profile / ".zcode",
            profile / ".zcode" / "v2",
            profile / ".zcode" / "cli",
        ):
            os.chmod(directory, 0o700)
        _private(
            profile / ".zcode" / "v2" / "provider_config.json",
            json.dumps(document, ensure_ascii=False),
            "could not write the private ZCode config",
        )
        _private(directive / "model", resolved_model, "could not write the ZCode state")
        _private(directive / "thinking", resolved_thinking, "could not write the ZCode state")
        self._write_common_state(name, role, cwd, binary)
        for suffix in ("session-id", "request", "line", "turn", "settled"):
            (directive / suffix).unlink(missing_ok=True)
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
        _private(directive / "pane", pane, "could not write the ZCode state")
        self._launch_pane(name)
        self._wait_ready(pane)
        self._after_ready(name, pane)
        return (
            f"spawned {name} role={role}{state.spawn_slot_suffix(slot, role)} agent=zcode"
            f" pane={pane} model={resolved_model} cwd={cwd}"
        )

    def resume(
        self,
        name: str,
        *,
        cwd: str | None,
        model: str | None,
        thinking: str | None,
        place: PlacePane,
        record: RecordSpawn,
    ) -> str:
        _validate_name(name)
        config.load_config(config.config_path())
        directive = _state_dir(name)
        profile = directive / "home"
        role_marker = environment.run_dir() / f"{name}.role"
        if not (profile / ".zcode").is_dir() or not role_marker.is_file():
            raise HdError(f"no stopped session for {name}")
        provider = profile / ".zcode" / "v2" / "provider_config.json"
        document = _provider_document_from(provider)
        if document is None:
            raise HdError(f"no stopped session for {name}")
        existing = _read(directive / "pane")
        if existing and self._agent_registered(existing):
            raise HdError(f"{name} is still running; stop it first")
        role = state.read_role(name)
        role_file = environment.skill_dir() / "roles" / f"{role}.md"
        if not role_file.is_file():
            raise HdError(f"no role file: {role_file}")
        config.role_tools(role)
        binary = _resolve_bin()
        saved_model = _read(directive / "model") or _resolved_model(document)
        saved_thinking = _read(directive / "thinking") or _resolved_thinking(document)
        if model and model != saved_model:
            raise HdError(
                f"zcode resume keeps the persisted model ({saved_model});"
                " change it with /model in the TUI"
            )
        if thinking and thinking != saved_thinking:
            raise HdError(
                f"zcode resume keeps the persisted thinking ({saved_thinking});"
                " change it in the TUI"
            )
        directory = cwd or _read(directive / "cwd") or os.getcwd()
        if not Path(directory).is_dir():
            raise HdError(f"no such directory: {directory}")
        directory = str(Path(directory).resolve())
        self._write_common_state(name, role, directory, binary)
        for suffix in ("request", "line", "turn", "settled"):
            (directive / suffix).unlink(missing_ok=True)
        (environment.run_dir() / f"{name}.mark").unlink(missing_ok=True)
        session_id = _session_id(directive / "events.jsonl")
        if session_id:
            _private(directive / "session-id", session_id, "could not save the ZCode session")
        pane = place(directory)
        saved_slot = state.read(name, "slot") or role
        saved_fallback = _read_optional(environment.run_dir() / f"{name}.fallback")
        record(
            pane,
            name=name,
            role=role,
            harness="zcode",
            model=saved_model,
            cwd=directory,
            slot=saved_slot,
            thinking=saved_thinking,
            fallback="[]" if saved_fallback is None else saved_fallback,
            keep_ask_state=True,
        )
        _private(directive / "pane", pane, "could not write the ZCode state")
        self._launch_pane(name)
        self._wait_ready(pane)
        self._after_ready(name, pane)
        return (
            f"spawned {name} role={role}{state.spawn_slot_suffix(saved_slot, role)}"
            f" agent=zcode pane={pane} model={saved_model} cwd={directory}"
        )

    def pane(self, name: str) -> str:
        return _read(_state_dir(name) / "pane")

    def has_pending_request(self, name: str) -> bool:
        return (_state_dir(name) / "request").is_file()

    def in_flight(self, name: str) -> bool:
        directive = _state_dir(name)
        return (directive / "request").is_file() and not (directive / "settled").is_file()

    def settled_state(self, name: str) -> str:
        return _read(_state_dir(name) / "settled")

    def exit_marker(self, name: str) -> str:
        directive = _state_dir(name)
        raw = _read(directive / "launcher-pid")
        if not PID_PATTERN.fullmatch(raw):
            return ""
        return str(directive / f"launcher-exit.{raw}")

    def print_exit(self, name: str) -> str:
        marker = self.exit_marker(name)
        detail = _read(Path(marker)) if marker else ""
        log_dir = _state_dir(name) / "log"
        tail = inspect.screen_tail(name, client=self.client, zcode=self)
        return (
            "STATUS: tui_exited\n"
            f"ZCode TUI exited before the turn completed; marker: {marker} ({detail});"
            f" diagnostics: {log_dir}\n"
            "--- screen tail:\n"
            f"{tail}"
        )

    def dispatch_prompt(
        self, name: str, message: str, *, timeout_ms: int, tag: str, no_wait: bool
    ) -> str:
        self._new_request(name, message, tag)
        self._send_line(name)
        if no_wait:
            return ""
        return self.wait_turn(name, timeout_ms)

    def wait_turn(self, name: str, timeout_ms: int) -> str:
        directive = _state_dir(name)
        events = directive / "events.jsonl"
        request = _read(directive / "request")
        if not request:
            return "no_request"
        offset = 0
        mark = reply.read_mark_file(state.path(name, "mark"))
        if mark is not None and mark[0] == str(events):
            offset = mark[1]
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        session = ""
        turn = ""
        while True:
            status = self._agent_status(self.pane(name), deadline - time.monotonic())
            if status == "blocked":
                return "blocked"
            if not session:
                pair = _find_prompt(events, request, offset)
                if pair is not None:
                    session, turn = pair
                    _write_private(directive / "turn", f"{session} {turn}")
                    with contextlib.suppress(OSError):
                        _write_private(directive / "session-id", session)
            if session and turn:
                outcome = _log_outcome(directive / "log", session, turn)
                if outcome in ("failed", "cancelled"):
                    _write_private(directive / "settled", outcome)
                    self._report(name, "idle")
                    return outcome
                if outcome == "completed":
                    verdict = "completed" if _stop_text(events, session, turn) else "no_reply"
                    _write_private(directive / "settled", verdict)
                    return verdict
            marker = self.exit_marker(name)
            if marker and Path(marker).is_file():
                _write_private(directive / "settled", "exited")
                return "exited"
            if time.monotonic() >= deadline:
                return "timeout"
            time.sleep(max(0.0, min(POLL_CEILING_S, deadline - time.monotonic())))

    def reply_text(self, name: str) -> str:
        directive = _state_dir(name)
        if _read(directive / "settled") != "completed":
            return ""
        events = directive / "events.jsonl"
        if not (directive / "turn").is_file() or not events.is_file():
            return ""
        session, _, turn = _read(directive / "turn").partition(" ")
        if not session or not turn:
            return ""
        return _stop_text(events, session, turn)

    def reply_ts(self, name: str) -> int | None:
        directive = _state_dir(name)
        if _read(directive / "settled") != "completed":
            return None
        events = directive / "events.jsonl"
        if not (directive / "turn").is_file() or not events.is_file():
            return None
        session, _, turn = _read(directive / "turn").partition(" ")
        if not session or not turn:
            return None
        return _stop_timestamp(events, session, turn)

    def provider_error(self, name: str) -> str:
        if _read(_state_dir(name) / "settled") != "failed":
            return ""
        return f"ZCode turn failed (diagnostics: {_state_dir(name) / 'log'})"

    def ctx(self, name: str) -> str:
        database = _state_dir(name) / "db" / "db.sqlite"
        if not database.is_file():
            return ""
        try:
            connection = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True)
        except (OSError, sqlite3.Error):
            return ""
        try:
            row = connection.execute(
                "SELECT input_tokens / 1000 FROM model_usage"
                " WHERE input_tokens > 0 ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            return ""
        finally:
            connection.close()
        if row is None or not isinstance(row[0], int) or isinstance(row[0], bool):
            return ""
        return f"{row[0]}k"

    def save_session(self, name: str) -> None:
        directive = _state_dir(name)
        session_id = _session_id(directive / "events.jsonl")
        if not session_id:
            (directive / "session-id").unlink(missing_ok=True)
            return
        _private(directive / "session-id", session_id, "could not save the ZCode session")

    def log_dir(self, name: str) -> str:
        return str(_state_dir(name) / "log")

    def _pane_alive(self, pane: str) -> bool:
        try:
            return self.client.pane_get(pane).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _agent_registered(self, pane: str) -> bool:
        try:
            return self.client.agent_get(pane).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            return False

    def _agent_status(self, pane: str, remaining: float) -> str:
        if not pane:
            return ""
        try:
            completed = self.client.agent_get(pane, timeout=max(MIN_PROBE_S, remaining))
        except (OSError, subprocess.TimeoutExpired):
            return ""
        value = json_field(completed, "result", "agent", "agent_status")
        return value if isinstance(value, str) else ""

    def _report(self, name: str, pane_state: str) -> None:
        pane = self.pane(name)
        if not pane:
            return
        try:
            self.client.pane_report_agent(
                pane, source=REPORT_SOURCE, agent=REPORT_AGENT, state=pane_state
            )
        except (OSError, subprocess.TimeoutExpired):
            return

    def _write_common_state(self, name: str, role: str, cwd: str, binary: Path) -> None:
        directive = _state_dir(name)
        message = "could not write the ZCode launcher state"
        _private(directive / "zcode-bin", str(binary), message)
        _private(directive / "cwd", cwd, message)
        _private(directive / "disallowed", _disallowed(role), message)
        self._write_runtime_config(name)
        self._write_context(name, role, cwd)

    def _write_runtime_config(self, name: str) -> None:
        directive = _state_dir(name)
        target = directive / "home" / ".zcode" / "cli" / "config.json"
        entry = {
            "type": "process",
            "command": "python3",
            "args": [str(_hook_path()), str(directive)],
            "timeoutMs": HOOK_TIMEOUT_MS,
        }
        payload = {
            "features": {"mcp": False, "subagent": False, "memory": False, "skill": False},
            "memory": {"use": False},
            "plugins": {"enabled": False},
            "skills": {"enabled": False},
            "hooks": {
                "enabled": True,
                "events": {event: [{"hooks": [copy.deepcopy(entry)]}] for event in HOOK_EVENTS},
            },
        }
        _private(
            target,
            json.dumps(payload, ensure_ascii=False),
            "could not write the private ZCode config",
        )

    def _write_context(self, name: str, role: str, cwd: str) -> None:
        roles = environment.skill_dir() / "roles"
        try:
            parts: list[str] = []
            for file in state.project_context_files(cwd):
                parts.append(file.read_text(encoding="utf-8"))
                parts.append("\n")
            parts.append((roles / f"{role}.md").read_text(encoding="utf-8"))
            parts.append("\n")
            parts.append((roles / "_envelope.md").read_text(encoding="utf-8"))
            _write_exact(_state_dir(name) / "context.md", "".join(parts))
        except OSError:
            raise HdError("could not write the ZCode context") from None

    def _launch_pane(self, name: str) -> None:
        directive = _state_dir(name)
        (directive / "launcher-pid").unlink(missing_ok=True)
        pane = self.pane(name)
        command = shlex.join(["python3", str(_launcher_path()), str(directive)])
        completed = self.client.pane_run(pane, command)
        if completed.returncode != 0:
            raise HdError("could not start the ZCode TUI")

    def _wait_ready(self, pane: str) -> None:
        completed = self.client.pane_wait_output(
            pane, match="Type a prompt", timeout_ms=READY_TIMEOUT_MS
        )
        if completed.returncode != 0:
            screen = self.client.pane_read(pane, source="visible")
            raise HdError(f"spawn: zcode did not become ready; screen:\n{screen.stdout}")

    def _after_ready(self, name: str, pane: str) -> None:
        marker = self.exit_marker(name)
        if marker and Path(marker).is_file():
            screen = self.client.pane_read(pane, source="visible")
            raise HdError(f"spawn: zcode exited during startup; marker: {marker}\n{screen.stdout}")
        status = self._agent_status(pane, READY_TIMEOUT_MS / 1000.0)
        if status not in ("idle", "working", "blocked", "done"):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                self.client.pane_report_agent(
                    pane, source=REPORT_SOURCE, agent=REPORT_AGENT, state="idle"
                )
        with contextlib.suppress(OSError, subprocess.TimeoutExpired):
            self.client.agent_rename(pane, environment.target(name))

    def _new_request(self, name: str, message: str, tag: str) -> None:
        directive = _state_dir(name)
        requests = directive / "requests"
        _private_dir(requests)
        sequence = sum(1 for entry in requests.iterdir() if entry.is_file()) + 1
        target = requests / f"{sequence:02d}-{tag.removesuffix('.md')}.md"
        _private(target, message, "could not save the ZCode request")
        _write_exact(directive / "request", str(target))
        quoted = json.dumps(str(target), ensure_ascii=False)
        _write_exact(
            directive / "line",
            f"Read the brief in {quoted} and execute it. End with the report envelope.",
        )
        for suffix in ("turn", "settled"):
            (directive / suffix).unlink(missing_ok=True)
        events = directive / "events.jsonl"
        state.write_mark(name, str(events), _line_count(events))

    def _send_line(self, name: str) -> None:
        directive = _state_dir(name)
        pane = self.pane(name)
        if not pane or not self._pane_alive(pane):
            raise HdError(f"zcode TUI for {name} is not running")
        line = _read(directive / "line")
        if not line:
            raise HdError(f"no ZCode request for {name}")
        if self.client.pane_send_text(pane, line).returncode != 0:
            raise HdError("could not deliver the ZCode request")
        if self.client.pane_send_keys(pane, "enter").returncode != 0:
            raise HdError("could not submit the ZCode request")


def _line_count(path: Path) -> int:
    try:
        return path.read_text(encoding="utf-8", errors="replace").count("\n")
    except OSError:
        return 0


def _provider_document_from(path: Path) -> dict[str, Any] | None:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        value: Any = json.loads(text)
    except json.JSONDecodeError:
        return None
    return _object(value)


def _provider_document(model: str, thinking: str) -> dict[str, Any]:
    source = _provider_source()
    if not os.access(source, os.R_OK):
        raise HdError(PROVIDER_MISSING)
    try:
        text = source.read_text(encoding="utf-8")
    except OSError:
        raise HdError(PROVIDER_MISSING) from None
    try:
        value: Any = json.loads(text)
    except json.JSONDecodeError:
        raise HdError(PROVIDER_ERROR) from None
    document = _object(value)
    if document is None:
        raise HdError(PROVIDER_ERROR)
    return render_provider(document, model, thinking)
