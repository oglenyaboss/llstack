from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from . import config, gitops, journal, progress, state, verify, wt
from . import env as environment
from .errors import HdError
from .locks import settle_lock
from .transport import ProgressSinkSpec, WorkerLaunch, WorkerStatus, WorkerTransport

PI_FLAGS = (
    "--no-extensions",
    "-e",
    "builtin:mcp",
    "-e",
    "builtin:tool-search",
    "-e",
    "builtin:codemode",
)
PI_MODEL_FLAGS = ("--no-context-files", "--no-skills", "--no-prompt-templates")


def fallback_text(fallback: Sequence[config.FallbackEntry]) -> str:
    payload = [
        {"harness": entry.harness, "model": entry.model, "thinking": entry.thinking}
        for entry in fallback
    ]
    return json.dumps(payload, separators=(",", ":"))


def _warn_stderr(message: str) -> None:
    try:
        fd: int | None = sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        fd = None
    if fd is not None:
        with contextlib.suppress(OSError):
            os.write(fd, f"{message}\n".encode("utf-8", "replace"))
        return
    try:
        sys.stderr.write(f"{message}\n")
        sys.stderr.flush()
    except OSError:
        pass


def _pi_session_cwd(session: str) -> str | None:
    try:
        with Path(session).open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "session":
                    continue
                cwd = record.get("cwd")
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        return None
    return None


def _directory(value: str | None) -> str:
    target = os.getcwd() if value is None else value
    if not os.path.isdir(target):
        raise HdError(f"no such directory: {target}")
    return os.path.abspath(target)


def _canonical_pi_model(model: str, catalog: str) -> str:
    normalized = state.normalize_model(model)
    rows = [line.split() for line in catalog.splitlines()]
    if "/" in normalized:
        provider, _, identifier = normalized.partition("/")
        for fields in rows:
            if len(fields) >= 2 and fields[0] == provider and fields[1] == identifier:
                return f"{fields[0]}/{fields[1]}"
    for fields in rows:
        if len(fields) >= 2 and fields[1] == normalized:
            return f"{fields[0]}/{fields[1]}"
    return normalized


def require_exact_pi_model(model: str, catalog: str, where: str) -> str:
    normalized = state.normalize_model(model)
    rows = [line.split() for line in catalog.splitlines()]
    if "/" in normalized:
        provider, _, identifier = normalized.partition("/")
        for fields in rows:
            if len(fields) >= 2 and fields[0] == provider and fields[1] == identifier:
                return f"{fields[0]}/{fields[1]}"
    for fields in rows:
        if len(fields) >= 2 and fields[1] == normalized:
            return f"{fields[0]}/{fields[1]}"
    tail = normalized.rsplit("/", 1)[-1]
    suggestions = [
        f"  {fields[0]}/{fields[1]}"
        for fields in rows[1:]
        if len(fields) >= 2 and tail in fields[1]
    ]
    raise HdError(
        f"{where}: pi has no exact model {normalized}"
        " (pi --model falls back to a fuzzy match);"
        f" exact IDs containing {tail}:\n" + "\n".join(suggestions)
    )


def validate_slot_models(
    path: Path,
    slot: str,
    resolved: config.ResolvedSlot,
    entries: list[tuple[str, str, str]],
    extensions: list[str],
) -> None:
    pi_entries = [
        (label, entry_model) for label, harness, entry_model in entries if harness == "pi"
    ]
    if pi_entries:
        catalog = pi_catalog(extensions)
        if catalog.returncode != 0:
            raise HdError(f"slot {slot}: pi --list-models failed in {path}")
        configured_pi = (
            _canonical_pi_model(resolved.configured_model, catalog.stdout)
            if resolved.configured_model and resolved.configured_harness == "pi"
            else ""
        )
        blocked_pi = tuple(
            _canonical_pi_model(item, catalog.stdout) for item in resolved.disallowed_models
        )
        for label, entry_model in pi_entries:
            canonical = require_exact_pi_model(
                entry_model, catalog.stdout, f"slot {label} ({path})"
            )
            config.check_disallowed_model(
                path,
                label,
                resolved.role,
                canonical,
                configured_pi,
                blocked_pi,
                normalize=lambda value: value.strip(),
            )


def _normalize_issue_number(label: str, value: str | None) -> str | None:
    if value is None:
        return None
    digits = value[1:] if value.startswith("#") else value
    if not digits.isascii() or not digits.isdigit() or int(digits) <= 0:
        raise HdError(f"invalid --{label}: {value!r} (expected positive issue number)")
    return str(int(digits))


def record_spawn(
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
    epic: str | None = None,
    issue: str | None = None,
) -> None:
    for suffix in ("pane", "target", "herdr-endpoint", "session", "turn-id", "reply-text"):
        state.remove(name, suffix)
    state.write_cwd(name, os.path.realpath(cwd))
    state.write_role(name, role)
    if not keep_ask_state:
        state.clear_pending(name)
        state.close_ask(name)
        state.remove(name, "brief-validated")
        state.clear_critic_disposition(name)
        state.clear_critic_state(name)
        state.remove(name, "red-exit")
        state.remove(name, "red-out")
        state.remove(name, "check-exit")
        state.remove(name, "check-out")
        state.write_failed_streak(name, 0)
    state.write_role(name, role)
    state.write_slot(name, slot)
    state.write_kind(name, harness)
    state.write_model(name, model)
    state.write_thinking(name, thinking)
    state.write_raw(name, "fallback", fallback + "\n")
    if epic is not None:
        state.write_epic(name, epic)
    elif not keep_ask_state:
        state.remove(name, "epic")
    if issue is not None:
        state.write_issue(name, issue)
    elif not keep_ask_state:
        state.remove(name, "issue")


def pi_extension_args(resolved: config.ResolvedSlot) -> list[str]:
    arguments = list(PI_FLAGS)
    for extension in resolved.extensions:
        arguments += ["-e", extension]
    return arguments


def pi_catalog(extensions: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["pi", *extensions, "--list-models"], capture_output=True, text=True)


def _chain(resolved: config.ResolvedSlot, slot: str) -> list[tuple[str, str, str]]:
    entries: list[tuple[str, str, str]] = []
    for line in config.chain_entries(resolved, slot):
        label, _, rest = line.partition("|")
        harness, _, model = rest.partition("|")
        entries.append((label, harness, model))
    return entries


def _cmd_spawn(
    name: str,
    slot: str,
    *,
    transport: WorkerTransport,
    agent: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    session: str | None = None,
    keep_ask_state: bool = False,
    epic: str | None = None,
    issue: str | None = None,
) -> tuple[str, WorkerStatus]:
    epic = _normalize_issue_number("epic", epic)
    issue = _normalize_issue_number("issue", issue)
    directory = _directory(cwd)
    probe = transport.probe(environment.run_dir(), name)
    if probe == "alive":
        raise HdError(f"worker {name} is already running")
    if probe != "dead":
        raise HdError(
            f"cannot verify worker {name} is not running (probe={probe}); refusing to spawn"
        )
    path = config.config_path()
    cfg = config.load_config(path)
    if not config.slot_known(cfg, slot):
        raise HdError(f"unknown slot {slot} in {path}")
    resolved = config.resolve_slot(cfg, slot, harness=agent, model=model, thinking=thinking)
    entries = _chain(resolved, slot)
    for index, (label, entry_harness, entry_model) in enumerate(entries):
        if index == 0 and agent is not None and entry_harness in config.RETIRED_HARNESSES:
            raise config.retired_agent_error(slot, entry_harness)
        config.check_harness(path, label, entry_harness)
        config.check_role_harness(path, label, resolved.role, entry_harness)
        if not entry_model:
            raise HdError(f"slot {label} has no model in {path}")
    role_file = environment.skill_dir() / "roles" / f"{resolved.role}.md"
    if not role_file.is_file():
        raise HdError(f"no role file: {role_file}")
    tools = config.role_tools(resolved.role)
    designer_top: Path | None = None
    if resolved.role == "designer":
        designer_top = wt.require_non_primary_worktree(directory)
    if session and resolved.harness == "pi":
        session = str(Path(session).resolve())
    if resolved.role == "designer" and session and resolved.harness == "pi":
        session_cwd = _pi_session_cwd(session)
        if not session_cwd and not keep_ask_state:
            raise HdError(
                f"designer spawn --session {session}: could not read the session cwd;"
                f" --cwd {directory} requires a session pinned to the same worktree"
            )
        if session_cwd:
            try:
                wt.require_non_primary_worktree(session_cwd)
            except HdError as error:
                raise HdError(
                    f"designer spawn rejects --session pinned to {session_cwd},"
                    f" not the requested worktree {directory}: {error}"
                ) from error
            if designer_top is None or Path(os.path.realpath(session_cwd)) != Path(
                os.path.realpath(directory)
            ):
                raise HdError(
                    f"designer spawn rejects --session pinned to {session_cwd},"
                    f" not the requested worktree {directory}"
                )
    extensions = pi_extension_args(resolved)
    validate_slot_models(path, slot, resolved, entries, extensions)
    pi_count = sum(1 for _, harness, _ in entries if harness == "pi")
    if resolved.role == "researcher" and pi_count and not resolved.pi_extensions:
        raise HdError(f"slot {slot} runs researcher on pi without pi_extensions in {path}")
    fallback = fallback_text(resolved.fallback)
    if not keep_ask_state:
        red = environment.run_dir() / f"{name}.red"
        if (red / "list").is_file():
            if not state.exists(name, "cwd"):
                raise HdError(
                    f"cannot spawn {name}: interrupted red run at {red} has no recorded cwd;"
                    " backup left intact"
                )
            old_cwd = state.read_cwd(name)
            if not Path(old_cwd).is_dir():
                raise HdError(
                    f"cannot spawn {name}: interrupted red run at {red} recorded cwd"
                    f" {old_cwd} is not a directory; backup left intact"
                )
            verify.restore_red(gitops.tree_root(old_cwd), red)
    run_dir = environment.run_dir()
    launch = WorkerLaunch(
        run_dir=run_dir,
        name=name,
        cwd=Path(directory),
        model=resolved.model,
        thinking=resolved.thinking or None,
        tools=tuple(item for item in tools.split(",") if item),
        system_prompts=(
            *state.project_context_files(directory),
            role_file,
            environment.skill_dir() / "roles" / "_envelope.md",
        ),
        extensions=(
            Path("builtin:mcp"),
            Path("builtin:tool-search"),
            Path("builtin:codemode"),
            *(Path(item) for item in resolved.extensions),
        ),
        session_dir=run_dir / "pi-sessions",
        resume_session=Path(session) if session else None,
        extra_env=tuple(sorted(wt.worktree_env(directory).items())),
        progress_target=progress.resolve_progress_target(
            environment.environment(), run_root=environment.run_root()
        ),
        progress_sink=ProgressSinkSpec(kind="sheprd", run_root=str(environment.run_root())),
    )
    status = transport.spawn(launch)
    record_spawn(
        name=name,
        role=resolved.role,
        harness="pi",
        model=resolved.model,
        cwd=directory,
        slot=slot,
        thinking=resolved.thinking,
        fallback=fallback,
        keep_ask_state=keep_ask_state,
        epic=epic,
        issue=issue,
    )
    state.write_cwd(name, os.path.realpath(directory))
    if status.session_file:
        state.write_session(name, status.session_file)
    return (
        f"spawned {name} role={resolved.role}{state.spawn_slot_suffix(slot, resolved.role)}"
        f" model={resolved.model} cwd={directory}",
        status,
    )


def _spawn_admitted(
    name: str,
    slot: str,
    *,
    transport: WorkerTransport,
    agent: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    session: str | None = None,
    keep_ask_state: bool = False,
    epic: str | None = None,
    issue: str | None = None,
    _admitted: bool = False,
    worktree: str | None = None,
    _launched: list[WorkerStatus] | None = None,
) -> tuple[str, WorkerStatus]:
    if worktree is not None:
        if cwd is not None:
            raise HdError("--wt and --cwd cannot be combined")
        with wt.named_admission(worktree) as target:
            return _spawn_admitted(
                name,
                slot,
                transport=transport,
                agent=agent,
                cwd=target,
                model=model,
                thinking=thinking,
                session=session,
                keep_ask_state=keep_ask_state,
                epic=epic,
                issue=issue,
                _admitted=True,
                _launched=_launched,
            )
    directory = _directory(cwd)

    def run() -> tuple[str, WorkerStatus]:
        output, status = _cmd_spawn(
            name,
            slot,
            transport=transport,
            agent=agent,
            cwd=directory,
            model=model,
            thinking=thinking,
            session=session,
            keep_ask_state=keep_ask_state,
            epic=epic,
            issue=issue,
        )
        if _launched is not None:
            _launched.append(status)
        return output, status

    if _admitted:
        return run()
    with wt.admission(directory):
        return run()


def cmd_spawn(
    name: str,
    slot: str,
    *,
    transport: WorkerTransport,
    agent: str | None = None,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
    session: str | None = None,
    epic: str | None = None,
    issue: str | None = None,
    keep_ask_state: bool = False,
    _admitted: bool = False,
    worktree: str | None = None,
) -> str:
    output, _status = _spawn_admitted(
        name,
        slot,
        transport=transport,
        agent=agent,
        cwd=cwd,
        model=model,
        thinking=thinking,
        session=session,
        keep_ask_state=keep_ask_state,
        epic=epic,
        issue=issue,
        _admitted=_admitted,
        worktree=worktree,
    )
    if os.environ.get("HD_CONFIG"):
        try:
            path = config.config_path()
            if config.is_temp_config_path(path):
                _warn_stderr(f"warning: HD_CONFIG points to temporary path {path}")
        except (OSError, RuntimeError):
            pass
    return output


def cmd_stop(name: str, *, transport: WorkerTransport) -> str:
    run_dir = environment.run_dir()
    status = transport.status(run_dir, name)
    session = status.session_file or state.read_session(name)
    if status.liveness == "dead" and not session and not state.exists(name, "role"):
        raise HdError(f"no worker {name}")
    if status.liveness == "dead" and not state.exists(name, "cwd"):
        raise HdError(f"no worker {name}")
    transport.stop(run_dir, name)
    if session:
        state.write_session(name, session)
    with settle_lock(run_dir, name):
        if state.exists(name, "ask-start") and not state.exists(name, "ask-end"):
            now = int(time.time())
            reply_ts = state.read_reply_ts(name)
            if reply_ts is None:
                turn_start = state.read_turn_start(name)
                start_ts = turn_start if turn_start is not None else state.read_submit_ts(name)
                state.write_reply_ts(name, now)
                if start_ts is not None:
                    state.write_model_s(name, state.read_model_s(name) + max(0, now - start_ts))
                elif not state.exists(name, "model-s"):
                    state.write_model_s(name, 0)
            elif not state.exists(name, "model-s"):
                turn_start = state.read_turn_start(name)
                start_ts = turn_start if turn_start is not None else state.read_submit_ts(name)
                if start_ts is not None:
                    state.write_model_s(name, max(0, reply_ts - start_ts))
                else:
                    state.write_model_s(name, 0)
            stop_turn_id = state.read_turn_id(name)
            if stop_turn_id is not None:
                ready_turn = None
                stop_handle = None
                try:
                    stop_handle = transport.wait_handle(run_dir, name, stop_turn_id)
                    ready_turn = stop_handle.wait(timeout_s=0.0)
                except Exception:  # noqa: BLE001 - stop must not fail on a peek
                    ready_turn = None
                finally:
                    if stop_handle is not None:
                        with contextlib.suppress(Exception):
                            stop_handle.cancel()
                if ready_turn is not None:
                    state.add_turn_counters(
                        name,
                        f"{ready_turn.generation}:{ready_turn.turn_id}",
                        compaction_starts=ready_turn.compaction_starts,
                        compaction_ends=ready_turn.compaction_ends,
                        compaction_errors=ready_turn.compaction_errors,
                        auto_retries=ready_turn.auto_retries,
                    )
            state.archive_ask_attempt(name, transport)
            state.drain_pending_wait_timeouts(name, run_dir)
            from . import ask as ask_module

            ask_module._persist_result(
                name,
                ask_id=state.read_ask_id(name),
                status="STATUS: stopped",
                final_outcome="stopped",
                gates=ask_module._recorded_gates(name),
                replace_staged=True,
            )
            journal.journal_ask(
                name,
                None,
                run_dir=run_dir,
                run_root=environment.run_root(),
                reply="",
                ctx="",
                status_override="STATUS: stopped",
                final_outcome="stopped",
            )
        state.remove(name, "mark")
        state.remove(name, "turn-id")
        state.close_ask(name)
    return f"stopped {name}; bring back with: hd resume {name}"


def _retired_resume_error(name: str) -> HdError:
    kind = state.read_kind(name)
    slot = state.read(name, "slot") or state.read_role(name) or name
    path = config.config_path()
    return HdError(
        f'cannot resume {name}: saved agent "{kind}" for slot {slot} is retired in {path}:'
        ' hd workers are pi-only now; change its "harness" to "pi" in that config,'
        f" then spawn a fresh agent instead of resuming {name}; saved state was left unchanged"
    )


def _resume_preflight(
    name: str,
    *,
    transport: WorkerTransport,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> tuple[str, str, str, dict[str, str], str]:
    if state.read_kind(name) in config.RETIRED_HARNESSES:
        raise _retired_resume_error(name)
    probe = transport.probe(environment.run_dir(), name)
    if probe == "alive":
        raise HdError(f"worker {name} is already running")
    if probe != "dead":
        raise HdError(
            f"cannot verify worker {name} is not running (probe={probe}); refusing to resume"
        )
    session = state.read_session(name)
    if not session or not Path(session).is_file() or not state.exists(name, "role"):
        raise HdError(f"no stopped session for {name}")
    role = state.read_role(name)
    slot = state.read(name, "slot", role)
    cfg = config.load_config(config.config_path())
    if not config.slot_known(cfg, slot):
        slot = role
    saved_fallback = state.read(name, "fallback") if state.exists(name, "fallback") else ""
    saved = {
        suffix: state.read(name, suffix)
        for suffix in ("cwd", "model", "thinking", "agent")
        if state.exists(name, suffix)
    }
    if cwd is not None:
        pinned = _pi_session_cwd(session) or saved.get("cwd")
        if pinned:
            if Path(cwd).resolve() != Path(pinned).resolve():
                raise HdError(
                    f"cannot change --cwd on Pi resume for {name}: pi --session pins the original "
                    f"cwd ({pinned}); use hd spawn {name} {slot} --cwd {cwd} for a fresh session"
                )
            saved["cwd"] = str(Path(pinned).resolve())
        else:
            saved["cwd"] = cwd
    if model is not None:
        saved["model"] = model
    if thinking is not None:
        saved["thinking"] = thinking
    config.check_role_harness(config.config_path(), slot, role, saved.get("agent") or "pi")
    return session, role, slot, saved, saved_fallback


def _resume_launch(
    name: str,
    preflight: tuple[str, str, str, dict[str, str], str],
    *,
    transport: WorkerTransport,
    _launched: list[WorkerStatus] | None = None,
) -> str:
    session, role, slot, saved, saved_fallback = preflight
    output, _status = _spawn_admitted(
        name,
        slot,
        transport=transport,
        agent=saved.get("agent"),
        cwd=saved.get("cwd"),
        model=saved.get("model"),
        thinking=saved.get("thinking"),
        session=session,
        keep_ask_state=True,
        _launched=_launched,
    )
    if saved_fallback and role not in config.STRICT_PIN_ROLES:
        try:
            parsed_fallback: object = json.loads(saved_fallback)
        except json.JSONDecodeError:
            parsed_fallback = None
        if isinstance(parsed_fallback, list) and all(
            isinstance(entry, dict) and str(entry.get("harness") or "pi") in config.HARNESSES
            for entry in parsed_fallback
        ):
            state.write_raw(name, "fallback", saved_fallback + "\n")
    return output


def _cmd_resume(
    name: str,
    *,
    transport: WorkerTransport,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> str:
    preflight = _resume_preflight(
        name, transport=transport, cwd=cwd, model=model, thinking=thinking
    )
    return _resume_launch(name, preflight, transport=transport)


def cmd_resume(
    name: str,
    *,
    transport: WorkerTransport,
    cwd: str | None = None,
    model: str | None = None,
    thinking: str | None = None,
) -> str:
    if state.read_kind(name) in config.RETIRED_HARNESSES:
        raise _retired_resume_error(name)
    # Preflight refusals (already running, missing session, wrong cwd,
    # retired harness) must not stop or mutate anything.
    preflight = _resume_preflight(
        name, transport=transport, cwd=cwd, model=model, thinking=thinking
    )
    directory = environment.run_dir()
    suffixes = (
        "cwd",
        "role",
        "slot",
        "agent",
        "model",
        "thinking",
        "fallback",
        "out",
        "mark",
        "session",
        "turn-id",
        "reply-text",
        "epic",
        "issue",
    )
    paths = [state.path(name, suffix) for suffix in suffixes]
    prior = {p.name: p.read_bytes() for p in paths if p.is_file()}
    launched: list[WorkerStatus] = []
    try:
        return _resume_launch(name, preflight, transport=transport, _launched=launched)
    except BaseException:
        # Only roll back a generation THIS invocation actually launched
        # (recorded by _spawn_admitted after transport.spawn succeeded).
        # A concurrent winner's generation is never ours to stop/restore.
        if launched:
            with contextlib.suppress(Exception):
                transport.stop(directory, name)
            for p in paths:
                if p.is_file() and p.name not in prior:
                    p.unlink()
            for filename, content in prior.items():
                (directory / filename).write_bytes(content)
        raise
