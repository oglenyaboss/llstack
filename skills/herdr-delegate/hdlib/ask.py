from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

from . import brief as briefs
from . import (
    config,
    gates,
    gitops,
    inspect,
    journal,
    locks,
    progress,
    reply,
    spawn,
    state,
    verify,
    wt,
)
from . import env as environment
from .errors import HdError
from .locks import settle_lock
from .transport import TurnResult, WorkerTransport

DEFAULT_TIMEOUT_MS = 540000
AUTOFIX_LIMIT = 2
READONLY_ROLES = ("reviewer", "scout", "advisor")
REPLY_SETTLE_DELAYS_S: tuple[float, ...] = (0.05, 0.1, 0.15, 0.2)
_SETTLE_HELD: ContextVar[bool] = ContextVar("hd_settle_held", default=False)
_SETTLE_DEPTH: ContextVar[int] = ContextVar("hd_settle_depth", default=0)


@dataclass(frozen=True)
class Settlement:
    output: str
    settled: bool


def _tree_snapshot(cwd: str) -> str:
    try:
        return gitops.snapshot_tree(cwd)
    except HdError:
        return ""


def _claims_file_counts(name: str) -> tuple[int, int, int, int, int]:
    try:
        raw = state.path(name, "claims").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0, 0, 0, 0, 0
    lines = raw.splitlines()
    if not lines:
        return 0, 0, 0, 0, 0
    fields = lines[0].split()
    if len(fields) != 4 or not all(field.isdigit() for field in fields):
        return 0, 0, 0, 0, 0
    cited, bad, absent, found = int(fields[0]), int(fields[1]), int(fields[2]), int(fields[3])
    missing_files = sum(1 for detail in lines[1 : bad + 1] if detail.endswith(": no such file"))
    return cited, bad, absent, found, missing_files


def _recorded_gates(name: str) -> dict[str, Any]:
    timings = state.read_gate_timings(name)
    check_exit = state.read(name, "check-exit")
    cumulative_check_timed_out = state.check_timed_out(name)
    check_timed_out = state.final_check_timed_out(name)
    check_ran = (
        state.exists(name, "check-exit")
        or cumulative_check_timed_out
        or timings["check_s"] is not None
    )
    check_fail = bool(check_exit.strip() and check_exit.strip() != "0")
    check_code = int(check_exit.strip()) if check_exit.strip().isdigit() else None
    red_exit = state.read(name, "red-exit")
    red_exit_present = state.exists(name, "red-exit")
    red_ran = red_exit_present or timings["red_s"] is not None
    red_errored = red_ran and not red_exit_present
    red_fail = red_exit.strip() == "0"
    red_code = int(red_exit.strip()) if red_exit.strip().isdigit() else None
    changed = state.read_lines(name, "changed")
    outside = state.read_lines(name, "outside")
    scope_ran = (
        timings["scope_s"] is not None
        or state.exists(name, "changed")
        or state.exists(name, "outside")
    )
    scope_ok = not state.scope_failed(name) and (not outside if scope_ran else True)
    claims_ran = timings["claims_s"] is not None
    cited = bad = absent = found = missing_files = 0
    if claims_ran:
        cited, bad, absent, found, missing_files = _claims_file_counts(name)
    claims_autofix = not (bad >= 20 and found == 0 and missing_files * 2 >= bad)
    claims_fail = bool((bad and claims_autofix) or found)
    claims_ok = not claims_fail and not (claims_ran and not claims_autofix and bad > 0)
    return {
        "check": {
            "ran": check_ran,
            "ok": not check_fail,
            "skipped": not check_ran,
            "exit_code": check_code,
            "timed_out": check_timed_out,
        },
        "red": {
            "ran": red_ran,
            "ok": not red_fail and not red_errored,
            "skipped": not red_ran,
            "exit_code": red_code,
        },
        "scope": {
            "ran": scope_ran,
            "ok": scope_ok,
            "skipped": not scope_ran,
            "changed": [_display_path(value) for value in changed],
            "outside": [_display_path(value) for value in outside],
            "base_diverged": state.read_base_diverged(name),
        },
        "claims": {
            "ran": claims_ran,
            "ok": claims_ok,
            "skipped": not claims_ran,
            "cited": cited,
            "bad": bad,
            "absent": absent,
            "found": found,
            "autofix_skipped": not claims_autofix,
        },
    }


def _persist_result(
    name: str,
    *,
    ask_id: str,
    status: str,
    final_outcome: str,
    gates: Mapping[str, Any],
    replace_staged: bool = False,
) -> None:
    if not ask_id:
        return
    if state.result_path(ask_id).is_file():
        still_open_current = (
            state.read_ask_id(name) == ask_id
            and state.exists(name, "ask-start")
            and not state.exists(name, "ask-end")
        )
        if not (replace_staged and still_open_current):
            if state.read_ask_id(name) == ask_id and state.read_last_result(name) != ask_id:
                state.write_last_result(name, ask_id)
            return
    out = state.read_out(name)
    cwd = state.read_cwd(name)
    payload: dict[str, Any] = {
        "schema_version": 1,
        "ask_id": ask_id,
        "name": name,
        "role": state.read_role(name),
        "model": state.read_model(name),
        "status": status,
        "final_outcome": final_outcome,
        "head": state.read_head(name),
        "base_tree": state.read_base(name),
        "tree_snapshot": _tree_snapshot(cwd),
        "brief_path": journal._brief(out),
        "payload_path": out,
        "gates": dict(gates),
    }
    state.write_result(name, ask_id, payload)


def _git_stdout(cwd: str, *args: str) -> tuple[int, str]:
    completed = subprocess.run(
        ["git", "-C", cwd, *args],
        capture_output=True,
        text=True,
    )
    return completed.returncode, completed.stdout.strip()


def _head_diverged(cwd: str, start_head: str, cur_head: str) -> bool:
    if not start_head or not cur_head or start_head == cur_head:
        return False
    ancestor_rc, _ = _git_stdout(cwd, "merge-base", "--is-ancestor", start_head, cur_head)
    if ancestor_rc != 0:
        return True
    merges_rc, merges_out = _git_stdout(
        cwd, "rev-list", "--merges", "-n", "1", f"{start_head}..{cur_head}"
    )
    return merges_rc == 0 and bool(merges_out)


def _tree_clean(cwd: str) -> bool:
    completed = subprocess.run(
        ["git", "-C", cwd, "status", "--porcelain", "-uall"],
        capture_output=True,
    )
    return completed.returncode == 0 and not completed.stdout


def _usage() -> NoReturn:
    from .cli import usage

    usage()


def _log_rejected(
    name: str,
    kind: str,
    reasons: Sequence[str],
    *,
    run_dir: Path,
    run_root: Path,
    role: str,
    cwd: str | None = None,
) -> None:
    try:
        journal.journal_rejected(
            name,
            kind,
            reasons,
            run_dir=run_dir,
            run_root=run_root,
            role=role,
            cwd=cwd,
        )
    except OSError as error:
        print(
            f"hd: warning: failed to record rejection in journal: {error}",
            file=sys.stderr,
        )


def _kind(name: str) -> str:
    return state.read_kind(name)


def _agent_status(name: str, transport: WorkerTransport) -> str:
    return transport.status(environment.run_dir(), name).state


def _alive_name(transport: WorkerTransport) -> Callable[[str], bool]:
    def alive(name: str) -> bool:
        return transport.probe(environment.run_dir(), name) == "alive"

    return alive


def _alive_target(transport: WorkerTransport) -> Callable[[Path, str], bool]:
    def alive(run_dir: Path, target: str) -> bool:
        return transport.probe(run_dir, target) == "alive"

    return alive


def _session_entries(name: str, transport: WorkerTransport) -> list[str]:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        raise HdError(f"no session file for {name}")
    mark = reply.read_mark_file(state.path(name, "mark"))
    return reply.new_entries(session, mark)


def _turn_text_and_errors(name: str, transport: WorkerTransport) -> tuple[str, list[str]]:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        return state.read_reply_text(name), []
    try:
        entries = _session_entries(name, transport)
    except HdError:
        return state.read_reply_text(name), []
    return reply.reply_text(entries), reply.provider_errors(entries)


def _reply_text(name: str, transport: WorkerTransport) -> str:
    return _turn_text_and_errors(name, transport)[0]


def _terminal_empty(name: str, transport: WorkerTransport) -> bool:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        return False
    try:
        entries = _session_entries(name, transport)
    except HdError:
        return False
    return reply.terminal_empty_reply(entries)


def _provider_error(name: str, transport: WorkerTransport) -> str:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        return ""
    return reply.provider_error(_session_entries(name, transport))


def _provider_errors(name: str, transport: WorkerTransport) -> list[str]:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        return []
    return reply.provider_errors(_session_entries(name, transport))


def _reply_ts(name: str, transport: WorkerTransport) -> int:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        return int(time.time())
    replied = reply.reply_ts(_session_entries(name, transport))
    return replied if replied is not None else int(time.time())


def _error_ts(name: str, transport: WorkerTransport) -> int:
    session = state.agent_session(name, transport)
    if not session or not Path(session).is_file():
        return int(time.time())
    failed = reply.error_ts(_session_entries(name, transport))
    return failed if failed is not None else int(time.time())


def _close_turn_model_time(name: str, ended: int) -> None:
    turn_start = state.read_turn_start(name)
    if turn_start is None:
        return
    state.write_model_s(name, state.read_model_s(name) + max(0, ended - turn_start))
    state.remove(name, "turn-start")


def _ctx(name: str, transport: WorkerTransport) -> str:
    return state.agent_ctx(name, transport)


def _screen_tail(name: str, transport: WorkerTransport) -> str:
    return inspect.screen_tail(name, transport=transport)


def _elapsed(name: str) -> str:
    start = state.read_ask_start(name)
    if start is None:
        return ""
    seconds = max(0, int(time.time()) - start)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m{seconds % 60}s"


class _DeadlineExceeded(Exception):
    pass


def _check_deadline(deadline: float) -> None:
    if time.monotonic() >= deadline:
        raise _DeadlineExceeded


def _gate_timeout(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _DeadlineExceeded
    return remaining


def record_wait_timeout(name: str, expected_ask_id: str | None) -> None:
    def record() -> None:
        state.increment_wait_timeouts(name, expected_ask_id)

    if _SETTLE_HELD.get():
        record()
        return
    try:
        with settle_lock(environment.run_dir(), name, timeout_s=0.0):
            record()
    except HdError:
        if expected_ask_id and not state.exists(name, "ask-end"):
            state.write_pending_wait_timeout(name, expected_ask_id)
        return


def _accumulate_turn_counters(name: str, turn: TurnResult) -> None:
    state.add_turn_counters(
        name,
        f"{turn.generation}:{turn.turn_id}",
        compaction_starts=turn.compaction_starts,
        compaction_ends=turn.compaction_ends,
        compaction_errors=turn.compaction_errors,
        auto_retries=turn.auto_retries,
    )


def _red_skip_reason(value: str) -> str | None:
    if not briefs.is_red_skip(value):
        return None
    rest = value.strip()[len("skip") :].strip()
    if rest.startswith("(") and rest.endswith(")"):
        rest = rest[1:-1].strip()
    else:
        rest = rest.lstrip(" :\u2014\u2013-").strip()
    return rest or "skip"


def _journal_timeout(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return min(locks.JOURNAL_TIMEOUT_S, max(0.0, deadline - time.monotonic()))


def _ack_turn(name: str, turn: TurnResult, transport: WorkerTransport) -> None:
    if turn.turn_id and turn.turn_id > 0:
        transport.ack_turn(environment.run_dir(), name, turn.turn_id)


def _wait_turn(name: str, deadline: float, transport: WorkerTransport) -> TurnResult | None:
    turn_id = state.read_turn_id(name)
    if turn_id is None:
        status_obj = transport.status(environment.run_dir(), name)
        if status_obj.state == "blocked_ui":
            return TurnResult(
                turn_id=0,
                generation=status_obj.generation,
                status="blocked_ui",
                text="",
                error=None,
                ctx=status_obj.ctx,
                blocked_ui=status_obj.blocked_ui,
                session_file=status_obj.session_file,
            )
        session_path = state.agent_session(name, transport)
        if session_path and not Path(session_path).is_file() and state.exists(name, "ask-start"):
            raise HdError(f"no session file for {name}")
        text, errors = _turn_text_and_errors(name, transport)
        provider = _provider_error(name, transport)
        status = "provider_error" if provider else "done"
        return TurnResult(
            turn_id=0,
            generation=0,
            status=status,  # type: ignore[arg-type]
            text=text,
            error=provider or None,
            ctx="",
            blocked_ui=None,
            session_file=state.agent_session(name, transport) or None,
        )
    handle = transport.wait_handle(environment.run_dir(), name, turn_id)
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        return handle.wait(timeout_s=remaining)
    finally:
        with contextlib.suppress(Exception):
            handle.cancel()


def _prompt_turn(
    name: str, message: str, transport: WorkerTransport, *, close_on_error: bool = True
) -> int:
    state.write_turn_start(name, int(time.time()))
    try:
        turn_id = transport.prompt(environment.run_dir(), name, message)
    except HdError as error:
        if close_on_error:
            ask_id = state.read_ask_id(name)
            if ask_id and state.exists(name, "ask-start") and not state.exists(name, "ask-end"):
                _persist_result(
                    name,
                    ask_id=ask_id,
                    status="STATUS: failed",
                    final_outcome="fail",
                    gates=_recorded_gates(name),
                )
            state.close_ask(name)
        raise HdError(str(error)) from None
    state.write_turn_id(name, turn_id)
    return turn_id


def _report_phase(
    name: str, phase: str, transport: WorkerTransport, deadline: float | None = None
) -> None:
    if deadline is not None and deadline - time.monotonic() <= 0.02:
        return
    try:
        run_dir = environment.run_dir()
        target = progress.resolve_cached_progress_target(
            environment.environment(),
            run_root=environment.run_root(),
            run_dir=run_dir,
            name=name,
        )
        if target is not None:
            progress.report_phase(
                environment.run_root(),
                target,
                run_dir,
                name,
                phase,
                owner="gate",
                probe_fn=transport.probe,
                deadline=deadline,
            )
    except Exception:
        return


def _report_outcome(
    name: str, outcome: str, transport: WorkerTransport, deadline: float | None = None
) -> None:
    if deadline is not None and deadline - time.monotonic() <= 0.02:
        return
    try:
        run_dir = environment.run_dir()
        target = progress.resolve_cached_progress_target(
            environment.environment(),
            run_root=environment.run_root(),
            run_dir=run_dir,
            name=name,
        )
        if target is not None:
            progress.report_outcome(
                environment.run_root(),
                target,
                run_dir,
                name,
                outcome,
                owner="gate",
                probe_fn=transport.probe,
                deadline=deadline,
            )
    except Exception:
        return


def _pending_superseded(name: str, pending: dict[str, Any]) -> bool:
    old_turn_id = pending["data"].get("old_turn_id")
    current_turn_id = state.read_turn_id(name)
    return (
        isinstance(old_turn_id, int)
        and current_turn_id is not None
        and current_turn_id != old_turn_id
    )


def dispatch_pending_prompt(
    name: str,
    *,
    transport: WorkerTransport,
    deadline: float,
    record_prefix: bool = True,
) -> bool:
    """Commit counters and dispatch a persisted pending prompt exactly once."""
    pending = state.read_pending(name)
    if pending is None:
        return False
    if _pending_superseded(name, pending):
        state.clear_pending(name)
        state.remove(name, "pending-prefix")
        return False
    _check_deadline(deadline)
    kind = str(pending["kind"])
    data = pending["data"]
    if kind == "fallback":
        advanced = advance_fallback_pending(name, transport=transport, deadline=deadline)
        if advanced is not None:
            pending = advanced
            kind = str(pending["kind"])
            data = pending["data"]
        _check_deadline(deadline)
    if kind == "retry":
        state.touch_retried(name)
        state.touch_ask_retried(name)
        _close_turn_model_time(name, int(data.get("failed_at") or time.time()))
    elif kind == "autofix":
        state.remove(name, "check-timeout-pending")
        state.write_autofix(name, int(data.get("rounds") or 0))
        reasons = data.get("reasons")
        new_reasons = [str(item) for item in reasons] if isinstance(reasons, list) else []
        existing_reasons = state.read_lines(name, "autofix-reasons")
        state.write_lines(
            name,
            "autofix-reasons",
            [*existing_reasons, *[key for key in new_reasons if key not in existing_reasons]],
        )
        causes_value = data.get("causes")
        causes = (
            [str(item) for item in causes_value] if isinstance(causes_value, list) else new_reasons
        )
        state.append_autofix_history(name, int(data.get("rounds") or 0), causes)
    prefix = ""
    if kind == "fallback":
        prefix = str(data.get("line") or "")
    elif kind == "autofix":
        prefix = str(data.get("output") or "")
    if record_prefix and prefix:
        state.write(name, "pending-prefix", prefix)
    if kind == "fallback":
        _report_phase(name, "fallback", transport, deadline=deadline)
    try:
        _prompt_turn(name, str(pending["message"]), transport, close_on_error=False)
    except HdError:
        state.clear_pending(name)
        state.remove(name, "pending-prefix")
        if state.exists(name, "ask-start") and not state.exists(name, "ask-end"):
            now = int(time.time())
            reply_ts = state.read_reply_ts(name)
            if reply_ts is None:
                state.write_reply_ts(name, now)
                turn_start = state.read_turn_start(name)
                start_ts = turn_start if turn_start is not None else state.read_submit_ts(name)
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
            dead = transport.probe(environment.run_dir(), name) == "dead"
            status_override = "STATUS: worker_exited" if dead else "STATUS: failed"
            state.archive_ask_attempt(name, transport)
            outcome = "worker_exited" if dead else "fail"
            journal.journal_ask(
                name,
                None,
                run_dir=environment.run_dir(),
                run_root=environment.run_root(),
                reply="",
                ctx="",
                status_override=status_override,
                timeout_s=_journal_timeout(deadline),
                final_outcome=outcome,
            )
            _persist_result(
                name,
                ask_id=state.read_ask_id(name),
                status=status_override,
                final_outcome=outcome,
                gates=_recorded_gates(name),
            )
        state.close_ask(name)
        raise
    if kind == "autofix":
        state.remove(name, "reply-ts")
    state.clear_pending(name)
    return True


def advance_fallback_pending(
    name: str,
    *,
    transport: WorkerTransport,
    deadline: float,
) -> dict[str, Any] | None:
    pending = state.read_pending(name)
    if pending is None or pending["kind"] != "fallback":
        return pending
    data = pending["data"]
    if data.get("phase") != "pre":
        return pending
    _check_deadline(deadline)
    _report_phase(name, "fallback", transport, deadline=deadline)
    state.archive_ask_attempt(name, transport)
    line = _fallback_switch(name, str(data.get("error") or "provider error"), transport=transport)
    archived = data.get("archived")
    state.append_archived_provider_errors(
        name,
        [str(item) for item in archived] if isinstance(archived, list) else [],
    )
    _close_turn_model_time(name, int(data.get("failed_at") or time.time()))
    new_data = {**data, "phase": "prompt", "line": line}
    state.write_pending(name, "fallback", str(pending["message"]), new_data)
    return state.read_pending(name)


def resume_pending(
    name: str,
    timeout: int,
    *,
    transport: WorkerTransport,
    deadline: float,
    expected_ask_id: str | None = None,
) -> Settlement | None:
    pending = state.read_pending(name)
    if pending is None:
        return None
    if _pending_superseded(name, pending):
        state.clear_pending(name)
        return None
    kind = str(pending["kind"])
    prefix = ""
    if kind == "fallback":
        advanced = advance_fallback_pending(name, transport=transport, deadline=deadline)
        if advanced is None:
            return None
        pending = advanced
        prefix = str(pending["data"].get("line") or "")
    elif kind == "autofix":
        prefix = str(pending["data"].get("output") or "")
    note = {
        "retry": "was retried after a provider error",
        "fallback": "moved to a fallback model",
        "autofix": "was sent an autofix round",
    }.get(kind, "has not finished")
    try:
        dispatched = dispatch_pending_prompt(
            name, transport=transport, deadline=deadline, record_prefix=False
        )
    except HdError:
        if kind == "autofix" and prefix:
            sys.stdout.write(prefix + "\n")
            sys.stdout.flush()
        raise
    if not dispatched:
        return None
    turn = _wait_turn(name, deadline, transport)
    if turn is None:
        parts = [part for part in (prefix, still_working(name, note, transport=transport)) if part]
        return Settlement("\n".join(parts), False)
    settled = settle_ask(
        name,
        timeout,
        transport=transport,
        deadline=deadline,
        turn=turn,
        expected_ask_id=expected_ask_id,
    )
    parts = [part for part in (prefix, settled.output) if part]
    return Settlement("\n".join(parts), settled.settled)


def still_working(
    name: str,
    note: str,
    *,
    transport: WorkerTransport,
) -> str:
    lines = [
        "STATUS: still_working",
        f"ctx={_ctx(name, transport)} elapsed={_elapsed(name)}",
    ]
    if note:
        lines.append(f"{name} {note}; continue with: hd wait {name}")
    return "\n".join(lines)


def _ask_message(brief: str, out: str) -> str:
    return (
        f"{brief}\n\n---\nOUTPUT_FILE: {out}\n"
        "Write the payload your role defines to OUTPUT_FILE. End your turn with the report"
        " envelope from your role instructions.\n"
    )


def _git(cwd: str | Path, *args: str) -> str:
    completed = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True)
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def _display_path(value: str) -> str:
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "replace")


def _display_paths(values: Sequence[str]) -> str:
    return "\n".join(_display_path(value) for value in values)


def _clear_red_artifacts(name: str) -> None:
    state.remove(name, "red-exit")
    state.remove(name, "red-out")


def _restore_interrupted_red(name: str, cwd: str) -> list[str]:
    directory = environment.run_dir()
    red = directory / f"{name}.red"
    if not (red / "list").is_file():
        return []
    with settle_lock(directory, name):
        if not (red / "list").is_file():
            return []
        restored = verify.restore_red(gitops.tree_root(cwd), red)
    return [f"hd: restored {restored} files from an interrupted red run"]


def _read_brief_file(value: str) -> str:
    target = value[1:]
    try:
        return Path(target).read_text(encoding="utf-8").rstrip("\n")
    except OSError as error:
        raise HdError(f"cannot read brief {target}: {error.strerror or error}") from None


def _parse_ask_arguments(
    arguments: Sequence[str],
) -> tuple[str, str, int, bool, bool, bool]:
    if len(arguments) < 2 or not arguments[0] or not arguments[1]:
        _usage()
    name = arguments[0]
    brief = arguments[1]
    timeout = DEFAULT_TIMEOUT_MS
    no_wait = False
    json_output = False
    pinned_reviewer = False
    index = 2
    while index < len(arguments):
        flag = arguments[index]
        if flag == "--timeout":
            if index + 1 >= len(arguments):
                _usage()
            value = arguments[index + 1]
            if not value.isdigit():
                _usage()
            timeout = int(value)
            index += 2
        elif flag == "--no-wait":
            no_wait = True
            index += 1
        elif flag == "--json":
            json_output = True
            index += 1
        elif flag == "--pinned-reviewer":
            pinned_reviewer = True
            index += 1
        else:
            _usage()
    if json_output and not no_wait:
        _usage()
    if pinned_reviewer and not json_output:
        _usage()
    return name, brief, timeout, no_wait, json_output, pinned_reviewer


def _validate_pinned_reviewer(name: str) -> None:
    slot = state.read_slot(name)
    role = state.read_role(name)
    actual_model = state.read_model(name)
    if slot != "review-a":
        raise HdError(f"pinned reviewer requires slot review-a: {name} slot {slot or 'unknown'}")
    if role != "reviewer":
        raise HdError(f"pinned reviewer requires role reviewer: {name} role {role or 'unknown'}")
    path = config.config_path()
    cfg = config.load_config(path)
    if not config.slot_known(cfg, slot):
        raise HdError(f"pinned reviewer slot {slot} is not configured in {path}")
    resolved = config.resolve_slot(cfg, slot)
    if resolved.role != "reviewer":
        raise HdError(
            f"pinned reviewer requires slot {slot} role reviewer, resolves to {resolved.role}"
        )
    if not resolved.configured_model:
        raise HdError(f"pinned reviewer requires an explicit model in slot {slot} config {path}")
    if state.normalize_model(resolved.configured_model) != state.normalize_model(actual_model):
        raise HdError(
            f"pinned reviewer model mismatch for {name}: slot {slot} model"
            f" {resolved.configured_model} != actual model {actual_model}"
        )
    if resolved.fallback:
        raise HdError(
            f"pinned reviewer forbids fallback for slot {slot}: resolved fallback must be empty"
        )
    try:
        entries: Any = json.loads(state.read_fallback(name) or "[]")
    except json.JSONDecodeError:
        raise HdError(f"pinned reviewer invalid saved fallback for {name}") from None
    if not isinstance(entries, list) or entries:
        raise HdError(f"pinned reviewer forbids actual fallback for {name}")


def cmd_ask(arguments: Sequence[str], transport: WorkerTransport) -> str:
    name, brief, timeout, no_wait, json_output, pinned_reviewer = _parse_ask_arguments(arguments)
    if pinned_reviewer:
        _validate_pinned_reviewer(name)
    directory = environment.run_dir()
    prefix: list[str] = []
    brief_from_file = brief.startswith("@")
    if brief_from_file:
        brief = _read_brief_file(brief)
    check = briefs.extract_check(brief)
    red_field = briefs.extract_red(brief)
    role = state.read_role(name) or "unknown"
    if name == "sk" and transport.probe(directory, name) == "dead":
        prefix.append(spawn.cmd_spawn(name, "sidekick", transport=transport))
        role = state.read_role(name) or "unknown"
    try:
        briefs.validate_readonly_brief(role, brief)
    except HdError as error:
        rejected_kind = "readonly_check"
        if role == "ui-critic":
            brief_lines = brief.split("\n")
            has_check = any(briefs.CHECK_LINE.match(line) for line in brief_lines)
            has_scope_or_red = any(
                briefs.SCOPE_LINE.match(line) or briefs.RED_FIELD.match(line)
                for line in brief_lines
            )
            if not has_check and has_scope_or_red:
                rejected_kind = "ui_critic_brief"
        _log_rejected(
            name,
            rejected_kind,
            [str(error)],
            run_dir=directory,
            run_root=environment.run_root(),
            role=role,
        )
        raise

    if role == "designer":
        designer_cwd = state.read_cwd(name)
        try:
            wt.require_non_primary_worktree(designer_cwd)
        except HdError as error:
            _log_rejected(
                name,
                "designer_worktree",
                [str(error)],
                run_dir=directory,
                run_root=environment.run_root(),
                role=role,
                cwd=designer_cwd,
            )
            raise
        try:
            briefs.validate_designer_brief(brief)
        except HdError as error:
            _log_rejected(
                name,
                "designer_brief",
                [str(error)],
                run_dir=directory,
                run_root=environment.run_root(),
                role=role,
                cwd=designer_cwd,
            )
            raise

    if role == "sidekick":
        check = ""
        red_field = ""

    status = _agent_status(name, transport)
    if status not in ("idle", "done"):
        raise HdError(f"{name} is {status}, not ready for input")

    cwd = state.read_cwd(name)
    prefix.extend(_restore_interrupted_red(name, cwd))
    seq = len(list(directory.glob(f"{name}-*.md"))) + 1
    already_validated = state.brief_validated(name)
    if briefs.should_validate_worker_brief(
        role,
        brief,
        brief_from_file=brief_from_file,
        already_validated=already_validated,
    ):
        try:
            briefs.validate_worker_brief(brief, check)
        except HdError as error:
            reasons = [
                line.strip()
                for line in str(error).splitlines()
                if line.strip() and line.strip() != briefs.FIX_BRIEF_HINT
            ]
            _log_rejected(
                name,
                "worker_brief",
                reasons,
                run_dir=directory,
                run_root=environment.run_root(),
                role=role,
                cwd=cwd,
            )
            raise
    elif role == "worker" and already_validated:
        try:
            red_field = briefs.extract_red_followup(brief)
        except HdError as error:
            reasons = [
                line.strip()
                for line in str(error).splitlines()
                if line.strip() and line.strip() != briefs.FIX_BRIEF_HINT
            ]
            _log_rejected(
                name,
                "worker_brief",
                reasons,
                run_dir=directory,
                run_root=environment.run_root(),
                role=role,
                cwd=cwd,
            )
            raise
    head = _git(cwd, "rev-parse", "HEAD")
    branch = _git(cwd, "rev-parse", "--abbrev-ref", "HEAD") if head else ""
    if not branch:
        branch = "HEAD"
    run_root = environment.run_root()

    with locks.admit_lock(directory):
        refusal = gates.check_tree_exclusivity(
            name,
            role,
            run_dir=directory,
            cwd=cwd,
            alive=_alive_name(transport),
            status=lambda agent_name: _agent_status(agent_name, transport),
        )
        if refusal:
            _log_rejected(
                name,
                "tree_exclusivity",
                [refusal],
                run_dir=directory,
                run_root=run_root,
                role=role,
                cwd=cwd,
            )
            raise HdError(refusal)
        if role == "reviewer" and state.read_slot(name) != "skeptic" and head:
            root = str(gitops.tree_root(cwd))
            model = state.read_model(name)

            review_refusal: str | None = None

            def gate() -> str | None:
                nonlocal review_refusal
                review_refusal = gates.check_review_gate(
                    name,
                    root,
                    branch,
                    head,
                    model,
                    run_root=run_root,
                    alive=_alive_target(transport),
                )
                return review_refusal

            try:
                gates.record_review_ask(
                    name,
                    root,
                    branch,
                    head,
                    model,
                    run_dir=directory,
                    run_root=run_root,
                    gate=gate,
                )
            except HdError:
                if review_refusal:
                    _log_rejected(
                        name,
                        "review_gate",
                        [review_refusal],
                        run_dir=directory,
                        run_root=run_root,
                        role=role,
                        cwd=cwd,
                    )
                raise
        else:
            state.remove(name, "review-id")
        state.write_ask_start(name, int(time.time()))
        state.remove(name, "submit-ts")
        state.remove(name, "turn-start")
        state.remove(name, "reply-ts")
        state.remove(name, "model-s")
        state.remove(name, "gates-s")
        state.remove(name, "provider-errors")
        state.remove(name, "archived-provider-errors")
        with settle_lock(directory, name):
            state.write_ask_id(name, uuid.uuid4().hex)
            state.clear_ask_telemetry(name)
            state.remove(name, "ask-end")
        state.remove(name, "check-exit")
        state.remove(name, "check-out")
        state.remove(name, "changed")
        state.remove(name, "outside")
        state.remove(name, "concurrent")
        state.remove(name, "red-exit")
        state.remove(name, "turn-id")
        state.clear_pending(name)
        state.remove(name, "reply-text")
        state.clear_critic_disposition(name)
        state.clear_critic_state(name)
        if role != "worker":
            _clear_red_artifacts(name)
        state.touch_brief_validated(name)

    expected_ask_id = state.read_ask_id(name)
    out = directory / f"{name}-{seq:02d}.md"
    session = state.agent_session(name, transport)
    state.remove(name, "retried")
    state.remove(name, "tried")
    state.remove(name, "tried-errors")
    state.remove(name, "autofix")
    state.remove(name, "autofix-reasons")
    state.write_head(name, head or None)
    state.write_out(name, str(out))
    brief_path = Path(str(out)[:-3] + ".brief") if str(out).endswith(".md") else out
    brief_path.write_text(brief + "\n", encoding="utf-8")
    state.write_check(name, check)
    state.set_red_skip(name, briefs.is_red_skip(red_field))
    state.write_red_skip_reason(name, _red_skip_reason(red_field))
    state.write_red_cmd(name, red_field if red_field and not briefs.is_red_skip(red_field) else "")
    state.write_scope(name, briefs.extract_scope_paths(brief, multiline=(role != "designer")))
    try:
        tree = gitops.snapshot_tree(cwd)
    except HdError:
        tree = ""
    state.write_base(name, tree)
    if role == "ui-critic":
        try:
            state.write_critic_state(name, verify.git_state_fingerprint_strict(cwd))
        except HdError:
            state.clear_critic_state(name)
    if role != "worker":
        _clear_red_artifacts(name)
    offset = 0
    if session and Path(session).is_file():
        offset = Path(session).read_bytes().count(b"\n")
    state.write_mark(name, session, offset)

    submitted = int(time.time())
    state.write_submit_ts(name, submitted)
    state.write_turn_start(name, submitted)
    message = _ask_message(brief, str(out))
    deadline = time.monotonic() + timeout / 1000.0
    _prompt_turn(name, message, transport)
    if no_wait:
        if json_output:
            payload = {
                "ask_id": expected_ask_id or state.read_ask_id(name),
                "role": state.read_role(name) or role,
                "model": state.read_model(name),
            }
            return json.dumps(payload, separators=(",", ":"))
        return "\n".join([*prefix, f"asked {name}"])
    turn = _wait_turn(name, deadline, transport)
    if turn is None:
        record_wait_timeout(name, expected_ask_id)
        return "\n".join([*prefix, still_working(name, "has not finished", transport=transport)])
    return "\n".join(
        [
            *prefix,
            finish(
                name,
                timeout,
                transport=transport,
                deadline=deadline,
                turn=turn,
                expected_ask_id=expected_ask_id,
            ),
        ]
    )


def _fallback_ready(name: str) -> bool:
    out = state.path(name, "out")
    if not out.is_file() or out.stat().st_size == 0:
        return False
    try:
        entries = json.loads(state.read_fallback(name) or "[]")
    except json.JSONDecodeError:
        return False
    return isinstance(entries, list) and len(entries) > 0


def _check_effective_chain_harnesses(slot: str, harness: str, model: str, thinking: str) -> None:
    path = config.config_path()
    if not path.is_file():
        return
    cfg = config.load_config(path)
    if not config.slot_known(cfg, slot):
        return
    resolved = config.resolve_slot(
        cfg, slot, harness=harness or None, model=model or None, thinking=thinking or None
    )
    config.check_harness(path, slot, resolved.harness)
    for entry in resolved.fallback:
        config.check_harness(path, f"{slot} fallback", entry.harness)


def _fallback_refusal(name: str) -> str:
    slot = state.read(name, "slot") or state.read_role(name)
    role = state.read_role(name)
    if role in config.STRICT_PIN_ROLES:
        return f"fallback skipped: role {role} does not allow a fallback chain"
    path = config.config_path()
    try:
        cfg = config.load_config(path)
    except HdError:
        cfg = None
    if (
        cfg is not None
        and config.slot_known(cfg, slot)
        and config.resolve_slot(cfg, slot).role == role
    ):
        try:
            entries = json.loads(state.read_fallback(name))
        except json.JSONDecodeError:
            entries = []
        if isinstance(entries, list) and entries and isinstance(entries[0], dict):
            for item in entries:
                if not isinstance(item, dict):
                    continue
                item_harness = str(item.get("harness") or "")
                if not item_harness:
                    continue
                try:
                    config.check_harness(path, slot, item_harness)
                except HdError:
                    if item_harness in config.RETIRED_HARNESSES:
                        return (
                            f'fallback skipped: saved fallback harness "{item_harness}" is retired;'
                            ' hd workers are pi-only now; use "pi"'
                        )
                    return f"fallback skipped: saved fallback harness '{item_harness}' is not valid"
            next_harness = str(entries[0].get("harness") or "")
            next_model = str(entries[0].get("model") or "")
            next_thinking = str(entries[0].get("thinking") or "")
            try:
                resolved = config.resolve_slot(
                    cfg,
                    slot,
                    harness=next_harness or None,
                    model=next_model or None,
                    thinking=next_thinking or None,
                )
                _check_effective_chain_harnesses(slot, next_harness, next_model, next_thinking)
                if resolved.disallowed_models:
                    chain_entries: list[tuple[str, str, str]] = []
                    for idx, item in enumerate(entries):
                        if not isinstance(item, dict):
                            continue
                        label = slot if idx == 0 else f"{slot} fallback[{idx - 1}]"
                        chain_entries.append(
                            (
                                label,
                                str(item.get("harness") or resolved.harness),
                                str(item.get("model") or ""),
                            )
                        )
                    spawn.validate_slot_models(
                        path, slot, resolved, chain_entries, spawn.pi_extension_args(resolved)
                    )
            except HdError as error:
                return f"fallback skipped: {error}"
        return ""
    return f"fallback skipped: slot {slot} no longer resolves to role {role} in {path}"


def _fallback_switch_inner(
    name: str,
    error: str,
    *,
    transport: WorkerTransport,
) -> str:
    try:
        entries = json.loads(state.read_fallback(name))
    except json.JSONDecodeError:
        raise HdError(f"invalid fallback list for {name}") from None
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        raise HdError(f"invalid fallback list for {name}")
    entry: dict[str, Any] = entries[0]
    rest = entries[1:]
    harness = str(entry.get("harness") or "")
    model = str(entry.get("model") or "")
    thinking = str(entry.get("thinking") or "")
    slot = state.read(name, "slot") or state.read_role(name)
    if harness:
        config.check_harness(config.config_path(), slot, harness)
    _check_effective_chain_harnesses(slot, harness, model, thinking)
    old = state.read_model(name)
    out = state.read_out(name)
    run_dir = environment.run_dir()
    transport.stop(run_dir, name)
    if transport.probe(run_dir, name) != "dead":
        raise HdError(f"cannot confirm {name} holder is dead before fallback spawn")
    state.append_tried(name, old)
    line = f"--- fallback: {old} → {model}: {error}"
    state.write_tried_errors(
        name,
        [
            *state.read_tried_errors(name),
            reply.sanitize_provider_error(error.replace("\n", " ")),
        ],
    )
    spawn.cmd_spawn(
        name,
        state.read(name, "slot") or state.read_role(name),
        transport=transport,
        cwd=state.read_cwd(name),
        agent=harness or None,
        model=model or None,
        thinking=thinking or None,
        keep_ask_state=True,
        _admitted=True,
    )
    state.write_raw(
        name,
        "fallback",
        json.dumps(rest, separators=(",", ":")) + "\n",
    )
    state.write_out(name, out)
    state.remove(name, "mark")
    state.remove(name, "retried")
    state.remove(name, "turn-id")
    state.remove(name, "reply-text")
    return line


def _fallback_switch(
    name: str,
    error: str,
    *,
    transport: WorkerTransport,
) -> str:
    from . import wt

    with wt.admission(state.read_cwd(name)):
        return _fallback_switch_inner(name, error, transport=transport)


def _fallback_message(name: str) -> str:
    out = state.read_out(name)
    brief_path = Path(out[:-3] + ".brief") if out.endswith(".md") else Path(f"{out}.brief")
    try:
        brief = brief_path.read_text(encoding="utf-8").rstrip("\n")
    except OSError as error:
        raise HdError(
            f"cannot read the fallback brief {brief_path}: {error.strerror or error};"
            f" the fallback for {name} was not started and the ask is still open"
        ) from None
    return (
        "A previous attempt at this brief ended on a provider error on another model. The"
        " working tree may hold its unfinished changes: check git status and git diff before"
        f" you start.\n\n{_ask_message(brief, out)}"
    )


def _claims_block(claims: verify.Claims) -> str:
    lines = [
        f"--- claims: {claims.cited} cited, {claims.bad} not found;"
        f" {claims.absent} absent, {claims.found} found in repo"
    ]
    if not claims.bad and not claims.found:
        return "\n".join(lines)
    lines.extend(claims.details[: min(claims.bad, 10)])
    for detail in claims.details[claims.bad : claims.bad + claims.found]:
        lines.append(_preview_detail(detail))
    return "\n".join(lines)


def _preview_detail(detail: str) -> str:
    prefix, separator, references = detail.partition(": ")
    if not separator:
        return detail
    parts = [part.strip() for part in references.split(",")]
    return f"{prefix}: {', '.join(parts[:5])}"


def _tail(path: str | Path, lines: int) -> str:
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace").rstrip("\n")
    except OSError:
        return ""
    return "\n".join(content.splitlines()[-lines:])


def _autofix_message(
    name: str,
    *,
    check_fail: bool,
    check_rc: str,
    outside_fail: bool,
    outside: str,
    claims: verify.Claims | None,
    claims_autofix: bool,
    claims_fail: bool,
    bad: int,
    found: int,
    red_fail: bool,
    red_block: str,
    needs_decision_claims: bool,
) -> str:
    directory = environment.run_dir()
    out = state.read_out(name)
    message = "hd checked your turn and a gate failed."
    if check_fail:
        message += (
            f"\nCheck `{state.read_check(name)}` exited {check_rc}."
            " Last 40 lines of its output:"
            f"\n{_tail(directory / f'{name}.check-out', 40)}"
        )
    if outside_fail:
        scope = " ".join(_display_path(value) for value in state.read_scope(name))
        message += (
            f"\nFiles changed outside Scope: {outside.replace(chr(10), ' ')}. Scope: {scope}."
            " Revert those files; if the brief requires them, say so under QUESTION."
        )
    if claims is not None and bad and claims_autofix:
        capped = bad if bad < 20 else 20
        message += (
            "\nThese citations in OUTPUT_FILE do not match the file:"
            f"\n{chr(10).join(claims.details[:capped])}"
        )
        if bad > 20:
            message += f"\n  ...and {bad - 20} more not shown"
    if claims is not None and found:
        capped = found if found < 20 else 20
        message += (
            "\nThese ABSENT strings occur in the repository:"
            f"\n{chr(10).join(claims.details[bad : bad + capped])}"
        )
        if found > 20:
            message += f"\n  ...and {found - 20} more not shown"
    if claims_fail:
        message += (
            "\nCorrect each line number or quote, or drop the claim. For an ABSENT string that"
            " occurs, replace the ABSENT line with the occurrences and why each does not count."
        )
    if red_fail:
        marker = "--- red: Check passes with the implementation reverted: "
        red_files = red_block[len(marker) :] if red_block.startswith(marker) else red_block
        message += (
            "\nCheck passes with your implementation files reverted to their state at the start"
            f" of this ask: {red_files}. The Acceptance tests must fail without the change: make"
            " them exercise the new behavior, keep each case as the brief gives it, and say under"
            " QUESTION if a case cannot fail without the change."
        )
    if needs_decision_claims:
        message += (
            f"\nFix the citations in OUTPUT_FILE {out}, keep your STATUS: needs_decision and"
            " QUESTION if the decision is still open, then end your turn with the report envelope."
        )
    else:
        message += (
            f"\nFix it within the same brief and Scope, update OUTPUT_FILE {out}, then end your"
            " turn with the report envelope."
        )
    return message.encode("utf-8", errors="surrogateescape").decode("utf-8", errors="replace")


def settle_ask(
    name: str,
    timeout: int,
    *,
    transport: WorkerTransport,
    deadline: float | None = None,
    turn: TurnResult | None = None,
    expected_ask_id: str | None = None,
) -> Settlement:
    effective_deadline = time.monotonic() + timeout / 1000.0 if deadline is None else deadline
    outermost = _SETTLE_DEPTH.get() == 0
    current_ask_id = state.read_ask_id(name)
    captured_ask_id = expected_ask_id if expected_ask_id else current_ask_id
    if expected_ask_id and captured_ask_id != current_ask_id:
        return Settlement(still_working(name, "has not finished", transport=transport), False)
    depth_token = _SETTLE_DEPTH.set(_SETTLE_DEPTH.get() + 1)
    try:
        try:
            result = _settle_ask_inner(
                name,
                timeout,
                transport=transport,
                deadline=effective_deadline,
                turn=turn,
                expected_ask_id=captured_ask_id,
            )
        except _DeadlineExceeded:
            if outermost:
                record_wait_timeout(name, captured_ask_id)
            return Settlement(still_working(name, "has not finished", transport=transport), False)
        if outermost and not result.settled and "STATUS: still_working" in result.output:
            record_wait_timeout(name, captured_ask_id)
    finally:
        _SETTLE_DEPTH.reset(depth_token)
    prefix = state.read(name, "pending-prefix")
    if prefix:
        state.remove(name, "pending-prefix")
        if not result.output.startswith(prefix):
            result = Settlement(prefix + "\n" + result.output, result.settled)
    return result


def _settle_ask_inner(
    name: str,
    timeout: int,
    *,
    transport: WorkerTransport,
    deadline: float,
    turn: TurnResult | None,
    expected_ask_id: str | None = None,
) -> Settlement:
    verify.raise_if_cancelled()
    resumed = resume_pending(
        name, timeout, transport=transport, deadline=deadline, expected_ask_id=expected_ask_id
    )
    if resumed is not None:
        return resumed
    directory = environment.run_dir()
    ask_id = expected_ask_id or state.read_ask_id(name)
    kind = _kind(name)
    if turn is None:
        turn = _wait_turn(name, deadline, transport)
        if turn is None:
            return Settlement(still_working(name, "has not finished", transport=transport), False)
    if turn.status == "blocked_ui":
        state.increment_blocked_ui_count(name, f"{turn.generation}:{turn.turn_id}")
        return Settlement(
            "STATUS: blocked_ui\n--- screen tail:\n" + _screen_tail(name, transport),
            False,
        )
    _accumulate_turn_counters(name, turn)
    if turn.status == "cancelled":
        _check_deadline(deadline)
        _ack_turn(name, turn, transport)
        lines = ["STATUS: cancelled"]
        if turn.error:
            lines.append(turn.error)
        if state.exists(name, "ask-start") and not state.exists(name, "ask-end"):
            ended = turn.ended_ts if turn.ended_ts is not None else int(time.time())
            if not state.exists(name, "reply-ts"):
                state.write_reply_ts(name, ended)
            _close_turn_model_time(name, ended)
            if not state.exists(name, "model-s"):
                submit_ts = state.read_submit_ts(name)
                state.write_model_s(name, max(0, ended - submit_ts) if submit_ts is not None else 0)
            state.write_reply_text(name, "STATUS: cancelled")
            state.archive_ask_attempt(name, transport)
            journal.journal_ask(
                name,
                None,
                run_dir=directory,
                run_root=environment.run_root(),
                reply="\n".join(lines),
                ctx=_ctx(name, transport),
                status_override=f"STATUS: {turn.status}",
                timeout_s=_journal_timeout(deadline),
                final_outcome="cancelled",
            )
        _persist_result(
            name,
            ask_id=ask_id,
            status="STATUS: cancelled",
            final_outcome="cancelled",
            gates=_recorded_gates(name),
        )
        _report_outcome(name, "clear", transport, deadline=deadline)
        return Settlement("\n".join(lines), True)
    if turn.status == "worker_exited":
        _check_deadline(deadline)
        _ack_turn(name, turn, transport)
        lines = ["STATUS: worker_exited"]
        if turn.error:
            lines.append(turn.error)
        elif turn.text:
            lines.append(turn.text)
        if state.exists(name, "ask-start") and not state.exists(name, "ask-end"):
            ended = turn.ended_ts if turn.ended_ts is not None else int(time.time())
            if not state.exists(name, "reply-ts"):
                state.write_reply_ts(name, ended)
            _close_turn_model_time(name, ended)
            if not state.exists(name, "model-s"):
                submit_ts = state.read_submit_ts(name)
                state.write_model_s(name, max(0, ended - submit_ts) if submit_ts is not None else 0)
            state.archive_ask_attempt(name, transport)
            journal.journal_ask(
                name,
                None,
                run_dir=directory,
                run_root=environment.run_root(),
                reply="\n".join(lines),
                ctx=_ctx(name, transport),
                status_override=f"STATUS: {turn.status}",
                timeout_s=_journal_timeout(deadline),
                final_outcome="worker_exited",
            )
        _persist_result(
            name,
            ask_id=ask_id,
            status="STATUS: worker_exited",
            final_outcome="worker_exited",
            gates=_recorded_gates(name),
        )
        _report_outcome(name, "exit", transport, deadline=deadline)
        return Settlement("\n".join(lines), True)
    if turn.status == "local_error":
        _check_deadline(deadline)
        _ack_turn(name, turn, transport)
        lines = [
            "STATUS: local_error",
            turn.error or "local error",
            f"agent={kind} model={state.read_model(name)}",
        ]
        _persist_result(
            name,
            ask_id=ask_id,
            status="STATUS: local_error",
            final_outcome="fail",
            gates=_recorded_gates(name),
        )
        _report_outcome(name, "err", transport, deadline=deadline)
        return Settlement("\n".join(lines), True)
    text = turn.text or _reply_text(name, transport)
    if turn.status == "provider_error":
        error = turn.error or _provider_error(name, transport) or "provider error"
    else:
        error = ""
        if _terminal_empty(name, transport):
            text = "STATUS: failed\nno final text in the reply (empty terminal response)"
    if error:
        if state.retried(name):
            skip = ""
            if _fallback_ready(name):
                skip = _fallback_refusal(name)
                if not skip:
                    message = _fallback_message(name)
                    archived_errors = [
                        reply.sanitize_provider_error(item)
                        for item in _provider_errors(name, transport)
                    ]
                    failed_at = _error_ts(name, transport)
                    _check_deadline(deadline)
                    state.write_pending(
                        name,
                        "fallback",
                        message,
                        {
                            "phase": "pre",
                            "error": error,
                            "archived": archived_errors,
                            "failed_at": failed_at,
                            "old_turn_id": turn.turn_id,
                        },
                    )
                    _check_deadline(deadline)
                    _ack_turn(name, turn, transport)
                    resumed = resume_pending(
                        name,
                        timeout,
                        transport=transport,
                        deadline=deadline,
                        expected_ask_id=expected_ask_id,
                    )
                    if resumed is not None:
                        return resumed
            lines = [
                "STATUS: provider_error",
                f"{error} (already retried once; check the working tree, then re-ask or re-brief)",
                f"agent={kind} model={state.read_model(name)}",
                f"models tried: {state.tried_text(name)}",
            ]
            if skip:
                lines.append(skip)
            _check_deadline(deadline)
            _ack_turn(name, turn, transport)
            archived_all = state.read_archived_provider_errors(name)
            session_all = _provider_errors(name, transport)
            merged_errors = [
                *archived_all,
                *[reply.sanitize_provider_error(item) for item in session_all],
            ]
            if error and error not in session_all:
                merged_errors.append(reply.sanitize_provider_error(error))
            state.write_provider_errors(name, merged_errors)
            state.archive_ask_attempt(name, transport)
            state.write_reply_text(name, "STATUS: provider_error")
            provider_status = "STATUS: provider_error"
            provider_outcome = "provider_error"
            if state.read_role(name) == "ui-critic":
                critic_kind_p: str | None = None
                critic_reason_p = ""
                critic_cwd = state.read_cwd(name)
                critic_base = state.read_base(name)
                critic_start_head = state.read_head(name)
                critic_cur_head = _git_stdout(critic_cwd, "rev-parse", "HEAD")[1]
                critic_scope = ""
                critic_changed: list[str] = []
                fingerprint_cur_p: str | None = None
                fingerprint_start = state.read_critic_state(name)
                critic_scope_started = int(time.time())
                critic_scope_failed_p = False
                if not critic_base:
                    critic_kind_p = "inconclusive"
                    critic_reason_p = "missing base snapshot"
                    critic_scope_failed_p = True
                    state.remove(name, "changed")
                    state.remove(name, "outside")
                elif (
                    not critic_start_head
                    or not critic_cur_head
                    or critic_start_head != critic_cur_head
                ):
                    critic_kind_p = "inconclusive"
                    if critic_start_head and critic_cur_head:
                        critic_reason_p = (
                            f"HEAD moved ({critic_start_head[:7]}..{critic_cur_head[:7]})"
                        )
                    else:
                        critic_reason_p = "missing or moved HEAD"
                    critic_scope_failed_p = True
                    state.remove(name, "changed")
                    state.remove(name, "outside")
                else:
                    try:
                        critic_changed = verify.diff_changed_strict(critic_cwd, critic_base)
                    except HdError as diff_error_p:
                        critic_kind_p = "inconclusive"
                        critic_reason_p = str(diff_error_p)
                        critic_scope_failed_p = True
                        state.remove(name, "changed")
                        state.remove(name, "outside")
                    else:
                        verify._write_lines(directory / f"{name}.changed", critic_changed)
                        verify._write_lines(directory / f"{name}.outside", critic_changed)
                        critic_scope = (
                            f"--- scope: {len(critic_changed)} changed,"
                            f" {len(critic_changed)} outside Scope"
                        )
                        if critic_changed:
                            critic_scope += "\n" + _display_paths(critic_changed)
                        try:
                            fingerprint_cur_p = verify.git_state_fingerprint_strict(critic_cwd)
                        except HdError as fingerprint_error_p:
                            critic_kind_p = "inconclusive"
                            critic_reason_p = str(fingerprint_error_p)
                            critic_scope_failed_p = True
                        else:
                            if fingerprint_start is None:
                                critic_kind_p = "inconclusive"
                                critic_reason_p = "missing critic state snapshot"
                                critic_scope_failed_p = True
                    state.set_gate_timing(name, "scope_s", int(time.time()) - critic_scope_started)
                if critic_kind_p is None and critic_changed:
                    critic_kind_p = "invalid"
                    critic_reason_p = f"{len(critic_changed)} file(s) changed during ui-critic ask"
                    critic_scope_failed_p = True
                if (
                    critic_kind_p is None
                    and fingerprint_start is not None
                    and fingerprint_cur_p is not None
                    and fingerprint_cur_p != fingerprint_start
                ):
                    critic_kind_p = "invalid"
                    critic_reason_p = "ui-critic modified git index or submodule state"
                    critic_scope_failed_p = True
                if critic_kind_p is not None:
                    if not critic_scope:
                        critic_scope = f"--- scope: unverifiable ({critic_reason_p})"
                    lines[0] = "STATUS: failed"
                    lines.append(critic_scope)
                    lines.append(f"--- critic: {critic_kind_p} ({critic_reason_p})")
                    state.write_critic_disposition(name, critic_kind_p, critic_reason_p)
                    provider_status = f"STATUS: {critic_kind_p}"
                    provider_outcome = "fail"
                else:
                    state.write_critic_disposition(name, "provider_error", error)
                if critic_scope_failed_p:
                    state.write_scope_failed(name)
                else:
                    state.remove(name, "scope-failed")
                journal.journal_ask(
                    name,
                    None,
                    run_dir=directory,
                    run_root=environment.run_root(),
                    reply=text,
                    ctx=_ctx(name, transport),
                    status_override=(
                        f"STATUS: {critic_kind_p}"
                        if critic_kind_p is not None
                        else "STATUS: provider_error"
                    ),
                    timeout_s=_journal_timeout(deadline),
                    final_outcome="fail" if critic_kind_p is not None else "provider_error",
                )
            else:
                journal.journal_ask(
                    name,
                    None,
                    run_dir=directory,
                    run_root=environment.run_root(),
                    reply=text,
                    ctx=_ctx(name, transport),
                    status_override="STATUS: provider_error",
                    timeout_s=_journal_timeout(deadline),
                    final_outcome="provider_error",
                )
            _persist_result(
                name,
                ask_id=ask_id,
                status=provider_status,
                final_outcome=provider_outcome,
                gates=_recorded_gates(name),
            )
            _report_outcome(
                name,
                "fail" if lines and lines[0] == "STATUS: failed" else "err",
                transport,
                deadline=deadline,
            )
            return Settlement("\n".join(lines), True)
        failed_at = _error_ts(name, transport)
        retry_message = (
            "Previous turn died on a provider error"
            f" ({error}). Continue the same task from where you stopped, then end with the"
            " report envelope."
        )
        _check_deadline(deadline)
        state.write_pending(
            name,
            "retry",
            retry_message,
            {"failed_at": failed_at, "old_turn_id": turn.turn_id},
        )
        _check_deadline(deadline)
        _ack_turn(name, turn, transport)
        resumed = resume_pending(
            name, timeout, transport=transport, deadline=deadline, expected_ask_id=expected_ask_id
        )
        if resumed is not None:
            return resumed
        return Settlement(still_working(name, "has not finished", transport=transport), False)
    archived_errors = state.read_archived_provider_errors(name)
    if text:
        replied = _reply_ts(name, transport)
        state.write_reply_ts(name, replied)
        _close_turn_model_time(name, replied)
    session_errors = _provider_errors(name, transport)
    state.write_provider_errors(
        name,
        [*archived_errors, *[reply.sanitize_provider_error(item) for item in session_errors]],
    )

    cwd = state.read_cwd(name)
    role = state.read_role(name)
    check = state.read_check(name)
    red_cmd = state.read_red_cmd(name)
    red_check = red_cmd or check
    custom_red = bool(red_cmd and red_cmd != check)
    check_block = ""
    check_env = {
        key: value
        for key, value in os.environ.items()
        if key != "HD_MAIN_ROOT" and not key.startswith("HD_WORKTREE_")
    }
    check_env.update(wt.worktree_env(cwd))
    gate_start = int(time.time())
    check_ran = False
    check_timed_out = False
    if check and role != "ui-critic":
        _report_phase(name, "check", transport, deadline=deadline)
        check_ran = True
        check_started = int(time.time())
        check_budget_s = _gate_timeout(deadline)
        verify._LAST_CHECK_TIMED_OUT.value = None
        check_rc_value, check_out = verify.run_check(
            check,
            cwd=cwd,
            run_dir=directory,
            name=name,
            env=check_env,
            timeout_s=check_budget_s,
        )
        timed_out_flag = getattr(verify._LAST_CHECK_TIMED_OUT, "value", None)
        check_timed_out = timed_out_flag is True or (
            timed_out_flag is None and check_rc_value == 124
        )
        if check_timed_out:
            state.write_check_timed_out(name)
            state.write_check_timeout_pending(name)
        state.write_final_check_timed_out(name, check_timed_out)
        state.set_gate_timing(name, "check_s", int(time.time()) - check_started)
        if not check_timed_out:
            state.remove(name, "check-timeout-pending")
        _check_deadline(deadline)
        block_lines = [f"--- check: {check}", f"exit={check_rc_value}"]
        tail = "\n".join(check_out.rstrip("\n").splitlines()[-20:])
        if tail:
            block_lines.append(tail)
        check_block = "\n".join(block_lines)
    else:
        state.remove(name, "check-exit")
        state.write_final_check_timed_out(name, False)

    scope_started = int(time.time())
    scope_ran = False
    changed = state.read_lines(name, "changed")
    outside: list[str] = []
    scope_block = ""
    scope_failed = False
    base_diverged = False
    base = state.read_base(name)
    start_head = state.read_head(name)
    cur_head = _git_stdout(cwd, "rev-parse", "HEAD")[1] if base and start_head else ""
    critic_block = ""
    critic_kind: str | None = None
    designer_unverifiable_reason: str | None = None
    if role == "ui-critic":
        critic_cur_head = _git_stdout(cwd, "rev-parse", "HEAD")[1]
        out_for_critic = state.read_out(name)
        payload_ok = False
        if out_for_critic:
            payload_path = Path(out_for_critic)
            if payload_path.is_file():
                try:
                    payload_ok = bool(
                        payload_path.read_text(encoding="utf-8", errors="replace").strip()
                    )
                except OSError:
                    payload_ok = False
        diff_error: str | None = None
        if base:
            scope_ran = True
            try:
                changed = verify.diff_changed_strict(cwd, base)
            except HdError as error:
                diff_error = str(error)
                changed = []
                outside = []
                scope_failed = True
                state.remove(name, "changed")
                state.remove(name, "outside")
            else:
                outside = list(changed)
                verify._write_lines(directory / f"{name}.changed", changed)
                verify._write_lines(directory / f"{name}.outside", outside)
                scope_block = f"--- scope: {len(changed)} changed, {len(outside)} outside Scope"
                if outside:
                    scope_block += "\n" + _display_paths(outside)
        else:
            scope_failed = True
            state.remove(name, "changed")
            state.remove(name, "outside")
            changed = []
            outside = []
        fingerprint_start = state.read_critic_state(name)
        fingerprint_cur: str | None = None
        fingerprint_error: str | None = None
        if base:
            try:
                fingerprint_cur = verify.git_state_fingerprint_strict(cwd)
            except HdError as fingerprint_exc:
                fingerprint_error = str(fingerprint_exc)
                scope_failed = True
            else:
                if fingerprint_start is None:
                    fingerprint_error = "missing critic state snapshot"
                    scope_failed = True
        critic_failure: tuple[str, str] | None = None
        if reply.reply_done(text) and not payload_ok:
            critic_failure = ("invalid", "OUTPUT_FILE is missing or empty")
        elif not base:
            critic_failure = ("inconclusive", "missing base snapshot")
            scope_failed = True
        elif not start_head or not critic_cur_head or start_head != critic_cur_head:
            if start_head and critic_cur_head:
                head_reason = f"HEAD moved ({start_head[:7]}..{critic_cur_head[:7]})"
            else:
                head_reason = "missing or moved HEAD"
            critic_failure = ("inconclusive", head_reason)
            scope_failed = True
        elif diff_error is not None:
            critic_failure = ("inconclusive", diff_error)
            scope_failed = True
        elif fingerprint_error is not None:
            critic_failure = ("inconclusive", fingerprint_error)
            scope_failed = True
        elif changed:
            critic_failure = (
                "invalid",
                f"{len(changed)} file(s) changed during ui-critic ask",
            )
            scope_failed = True
        elif (
            fingerprint_start is not None
            and fingerprint_cur is not None
            and fingerprint_cur != fingerprint_start
        ):
            critic_failure = ("invalid", "ui-critic modified git index or submodule state")
            scope_failed = True
        if critic_failure is not None:
            critic_kind, critic_reason = critic_failure
            state.write_critic_disposition(name, critic_kind, critic_reason)
            critic_block = f"--- critic: {critic_kind} ({critic_reason})"
            if not scope_block:
                scope_block = f"--- scope: unverifiable ({critic_reason})"
    elif base and role == "designer":
        designer_scope = state.read_scope(name)
        scope_ran = True
        try:
            changed = verify.diff_changed_strict(cwd, base)
        except HdError as error:
            designer_unverifiable_reason = str(error)
            scope_failed = True
            changed = []
            outside = []
            state.remove(name, "changed")
            state.remove(name, "outside")
            scope_block = f"--- scope: unverifiable ({designer_unverifiable_reason})"
        else:
            verify._write_lines(directory / f"{name}.changed", changed)
            outside = verify.run_scope(
                changed=changed,
                scope=designer_scope,
                run_dir=directory,
                name=name,
                role=role,
            )
            if _head_diverged(cwd, start_head, cur_head):
                base_diverged = True
                if start_head and cur_head:
                    designer_unverifiable_reason = (
                        f"HEAD diverged from ask start ({start_head[:7]} -> {cur_head[:7]})"
                    )
                else:
                    designer_unverifiable_reason = "HEAD diverged from ask start"
                scope_block = f"--- scope: unverifiable ({designer_unverifiable_reason})"
            else:
                scope_block = f"--- scope: {len(changed)} changed, {len(outside)} outside Scope"
                if outside:
                    scope_block += "\n" + _display_paths(outside)
    elif base:
        if (
            role in READONLY_ROLES
            and start_head
            and cur_head
            and start_head != cur_head
            and _tree_clean(cwd)
        ):
            state.remove(name, "changed")
            state.remove(name, "outside")
            changed = []
            scope_block = (
                f"--- scope: HEAD moved externally ({start_head[:7]}..{cur_head[:7]})"
                " with clean tree; skipping read-only scope check"
            )
        elif role in READONLY_ROLES and start_head and cur_head and start_head != cur_head:
            scope_ran = True
            outside = verify.run_scope(
                run_dir=directory, name=name, role=role, base=f"{cur_head}^{{tree}}"
            )
            changed = state.read_lines(name, "changed")
            base_diverged = True
            scope_block = f"--- scope: {len(changed)} changed, {len(outside)} outside Scope"
            if outside:
                scope_block += "\n" + _display_paths(outside)
            scope_block += (
                f"\n--- scope: HEAD moved externally ({start_head[:7]}..{cur_head[:7]});"
                " checked uncommitted files against current HEAD;"
                " skipping outside-Scope autofix"
            )
        else:
            scope_ran = True
            outside = verify.run_scope(run_dir=directory, name=name, role=role)
            changed = state.read_lines(name, "changed")
            scope = state.read_scope(name)
            if role not in READONLY_ROLES and _head_diverged(cwd, start_head, cur_head):
                base_diverged = True
            if scope or role in READONLY_ROLES:
                scope_block = f"--- scope: {len(changed)} changed, {len(outside)} outside Scope"
                if outside:
                    scope_block += "\n" + _display_paths(outside)
            if base_diverged:
                div_line = (
                    f"--- scope: HEAD diverged from ask start"
                    f" ({start_head[:7]} -> {cur_head[:7]});"
                    " skipping outside-Scope autofix"
                )
                scope_block = f"{scope_block}\n{div_line}" if scope_block else div_line
    else:
        state.remove(name, "changed")
        state.remove(name, "outside")
        if role == "designer":
            designer_unverifiable_reason = "missing base snapshot"
            scope_failed = True
            scope_block = f"--- scope: unverifiable ({designer_unverifiable_reason})"

    if scope_failed:
        state.write_scope_failed(name)
    else:
        state.remove(name, "scope-failed")
    if base_diverged:
        state.write_base_diverged(name)
    else:
        state.remove(name, "base-diverged")
    if scope_ran:
        state.set_gate_timing(name, "scope_s", int(time.time()) - scope_started)
    others = gates.run_concurrent(name, run_dir=directory, cwd=cwd, alive=_alive_name(transport))
    concurrent_block = ""
    if others:
        concurrent_block = (
            f"--- concurrent: {' '.join(others)} asked in this tree during this ask;"
            " changed files may be theirs"
        )

    claims: verify.Claims | None = None
    claims_block = ""
    claims_path = directory / f"{name}.claims"
    claims_path.unlink(missing_ok=True)
    out_path = state.read_out(name)
    if role in config.CODE_CLAIMS_ROLES and out_path and Path(out_path).is_file():
        _report_phase(name, "claims", transport, deadline=deadline)
        claims_started = int(time.time())
        claims = verify.run_claims(
            Path(out_path).read_text(encoding="utf-8", errors="replace"),
            cwd=cwd,
            claims_path=claims_path,
        )
        state.set_gate_timing(name, "claims_s", int(time.time()) - claims_started)
        claims_block = _claims_block(claims)

    red_block = ""
    red_files: list[str] = []
    _tests, red_files = verify.red_candidates(changed)
    red_rc: int | None = None
    if role in ("ui-critic", "designer"):
        _clear_red_artifacts(name)
    red_started = int(time.time())
    red_errored = False
    try:
        if role not in ("ui-critic", "designer"):
            if (
                (role or "worker") == "worker"
                and state.read(name, "check-exit").strip() == "0"
                and not state.exists(name, "concurrent")
                and not state.red_skip(name)
                and bool(changed)
                and reply.reply_done(text)
                and bool(_tests)
                and bool(red_files)
            ):
                _report_phase(name, "red", transport, deadline=deadline)
            red_rc = verify.run_red(
                red_check,
                cwd=cwd,
                red=directory / f"{name}.red",
                base=base,
                changed=changed,
                check_exit=state.read(name, "check-exit"),
                role=role or "worker",
                concurrent=state.exists(name, "concurrent"),
                red_skip=state.red_skip(name),
                done=reply.reply_done(text),
                must_pass_green=custom_red,
                env=check_env,
                deadline=deadline,
                out_path=directory / f"{name}.red-out",
                exit_path=directory / f"{name}.red-exit",
            )
    except TimeoutError:
        _check_deadline(deadline)
        raise
    except HdError as red_error:
        red_errored = True
        state.set_gate_timing(name, "red_s", int(time.time()) - red_started)
        _check_deadline(deadline)
        (directory / f"{name}.red-exit").unlink(missing_ok=True)
        red_block = f"--- red: error exit=1\nhd: {red_error}"
    if red_rc is not None:
        state.set_gate_timing(name, "red_s", int(time.time()) - red_started)
        label = f"Red `{red_check}`" if custom_red else "Check"
        if red_rc != 0:
            red_block = (
                f"--- red: {label} exit={red_rc} with {len(red_files)} implementation files"
                " at the ask's start"
            )
        else:
            red_block = (
                f"--- red: Check passes with the implementation reverted: "
                f"{' '.join(_display_path(value) for value in red_files)}"
            )

    _check_deadline(deadline)
    gate_end = int(time.time())
    state.write_gates_s(name, state.read_gates_s(name) + max(0, gate_end - gate_start))

    rounds = state.read_autofix(name)
    check_exit = state.read(name, "check-exit")
    outside_paths = state.read_lines(name, "outside")
    outside_text = _display_paths(outside_paths)
    check_fail = bool(check_exit.strip() and check_exit.strip() != "0")
    outside_fail = bool(
        outside_paths
        and state.read_scope(name)
        and not state.exists(name, "concurrent")
        and not base_diverged
        and role != "ui-critic"
        and designer_unverifiable_reason is None
    )
    red_exit = state.read(name, "red-exit")
    red_fail = red_exit.strip() == "0"
    bad = claims.bad if claims is not None else 0
    found = claims.found if claims is not None else 0
    missing_files = 0
    claims_autofix = True
    if bad >= 20 and found == 0 and claims is not None:
        for detail in claims.details[:bad]:
            if detail.endswith(": no such file"):
                missing_files += 1
        if missing_files * 2 >= bad:
            claims_autofix = False
    claims_fail = bool((bad and claims_autofix) or found)
    needs_decision_claims = (
        not reply.reply_done(text) and reply.reply_needs_decision(text) and claims_fail
    )
    if needs_decision_claims:
        check_fail = False
        outside_fail = False
        red_fail = False
    if not reply.reply_failed(text):
        state.write_failed_streak(name, 0)
    if (
        rounds < AUTOFIX_LIMIT
        and role != "ui-critic"
        and designer_unverifiable_reason is None
        and (
            (reply.reply_done(text) and (check_fail or outside_fail or claims_fail or red_fail))
            or needs_decision_claims
        )
    ):
        verify.raise_if_cancelled()
        rounds += 1
        claim_reasons: list[str] = []
        if bad and claims_autofix:
            claim_reasons.append(f"{bad} not found")
        if found:
            claim_reasons.append(f"{found} absent found")
        details: dict[str, str] = {}
        if check_fail:
            details["check"] = f"check exit={check_exit.strip()}"
        if outside_fail:
            details["scope"] = f"outside Scope: {outside_text.replace(chr(10), ' ')}"
        if claims_fail:
            details["claims"] = "claims: " + ", ".join(claim_reasons)
        if red_fail:
            details["red"] = "red: tests pass without the implementation"
        existing_reasons = state.read_lines(name, "autofix-reasons")
        new_reason_keys = [key for key in details if key not in existing_reasons]
        reason = "; ".join(details.values())
        message = _autofix_message(
            name,
            check_fail=check_fail,
            check_rc=check_exit.strip(),
            outside_fail=outside_fail,
            outside=outside_text,
            claims=claims,
            claims_autofix=claims_autofix,
            claims_fail=claims_fail,
            bad=bad,
            found=found,
            red_fail=red_fail,
            red_block=red_block,
            needs_decision_claims=needs_decision_claims,
        )
        output = f"--- autofix {rounds}/{AUTOFIX_LIMIT}: {reason}\n{message}"
        _report_phase(name, f"fix {rounds}/{AUTOFIX_LIMIT}", transport, deadline=deadline)
        _check_deadline(deadline)
        state.write_pending(
            name,
            "autofix",
            message,
            {
                "rounds": rounds,
                "reasons": new_reason_keys,
                "causes": list(details.keys()),
                "output": output,
                "old_turn_id": turn.turn_id,
            },
        )
        _check_deadline(deadline)
        _ack_turn(name, turn, transport)
        resumed = resume_pending(
            name, timeout, transport=transport, deadline=deadline, expected_ask_id=expected_ask_id
        )
        if resumed is not None:
            return resumed
        return Settlement(still_working(name, "has not finished", transport=transport), False)

    parts: list[str] = []
    if (
        (reply.reply_done(text) and not claims_autofix and not check_fail and not outside_fail)
        and not found
        and not red_fail
    ) or (reply.reply_needs_decision(text) and not claims_autofix and not found):
        has_elided_ref = claims is not None and any(
            "...:" in detail.lstrip().split(" ", 1)[0] for detail in claims.details[:bad]
        )
        hint = (
            " (found '...' in git ref — use exact commit/branch without '...')"
            if has_elided_ref
            else " (likely wrong ref, path prefix, or cwd)"
        )
        parts.append(
            f"--- autofix skipped: claims: {missing_files}/{bad} citations have no such file{hint}"
        )
    stop_block = ""
    if reply.reply_failed(text):
        mark_token = state.read(name, "mark").replace("\n", ":")
        failed_marker = (
            f"{state.read_submit_ts(name)}|{state.read_reply_ts(name)}"
            f"|{state.read(name, 'session')}|{mark_token}|{state.read_out(name)}"
        )
        prev_streak, prev_marker = state.read_failed_streak_state(name)
        if prev_marker != failed_marker:
            failed_streak = prev_streak + 1
            state.write_failed_streak(name, failed_streak, failed_marker)
        else:
            failed_streak = prev_streak
        if failed_streak >= 2:
            stop_block = (
                f"--- stop: {failed_streak} consecutive STATUS: failed;"
                " switch method or escalate to owner instead of retrying this agent"
            )
    state.write_reply_text(name, text)
    result_text = inspect.print_result(name, transport=transport, show_unsettled=False)
    if critic_kind is not None:
        critic_block = ""
    parts.append(result_text)
    timing_block = ""
    submit_ts = state.read_submit_ts(name)
    reply_ts_value = state.read_reply_ts(name)
    if submit_ts is not None and reply_ts_value is not None:
        timing_block = (
            f"--- timing: model={state.read_model_s(name)}s gates={state.read_gates_s(name)}s"
        )
        prov_errors = state.read_provider_errors(name)
        if prov_errors:
            timing_block += f" provider_errors={len(prov_errors)}"
    for block in (
        check_block,
        red_block,
        scope_block,
        claims_block,
        critic_block,
        concurrent_block,
        stop_block,
        timing_block,
    ):
        if block:
            parts.append(block)
    _check_deadline(deadline)
    verify.raise_if_cancelled()
    _check_deadline(deadline)
    _ack_turn(name, turn, transport)
    if (
        reply.reply_failed(result_text)
        or critic_kind is not None
        or check_fail
        or outside_fail
        or claims_fail
        or red_fail
        or designer_unverifiable_reason is not None
    ):
        final_outcome = "fail"
    elif reply.reply_needs_decision(result_text):
        final_outcome = "decide"
    elif reply.reply_done(result_text):
        final_outcome = "ok"
    else:
        final_outcome = "fail"
    check_code = int(check_exit.strip()) if check_exit.strip().isdigit() else None
    red_code = int(red_exit.strip()) if red_exit.strip().isdigit() else red_rc
    red_ran = red_rc is not None or red_errored
    claims_ran = claims is not None
    claims_ok = not claims_fail and not (claims_ran and not claims_autofix and bad > 0)
    gates_payload: dict[str, Any] = {
        "check": {
            "ran": check_ran,
            "ok": not check_fail,
            "skipped": not check_ran,
            "exit_code": check_code,
            "timed_out": check_timed_out,
        },
        "red": {
            "ran": red_ran,
            "ok": not red_fail and not red_errored,
            "skipped": not red_ran,
            "exit_code": red_code,
        },
        "scope": {
            "ran": scope_ran,
            "ok": not scope_failed and (not outside_paths if scope_ran else True),
            "skipped": not scope_ran,
            "changed": [_display_path(value) for value in changed],
            "outside": [_display_path(value) for value in outside_paths],
            "base_diverged": base_diverged,
        },
        "claims": {
            "ran": claims_ran,
            "ok": claims_ok,
            "skipped": not claims_ran,
            "cited": claims.cited if claims is not None else 0,
            "bad": bad,
            "absent": claims.absent if claims is not None else 0,
            "found": found,
            "autofix_skipped": not claims_autofix,
        },
    }
    status_text = f"STATUS: {critic_kind}" if critic_kind is not None else reply.status_line(text)
    _persist_result(
        name,
        ask_id=ask_id,
        status=status_text,
        final_outcome=final_outcome,
        gates=gates_payload,
    )
    state.archive_ask_attempt(name, transport)
    journal.journal_ask(
        name,
        claims,
        run_dir=directory,
        run_root=environment.run_root(),
        reply=text,
        ctx=_ctx(name, transport),
        now=datetime.fromtimestamp(gate_end).astimezone(),
        status_override=f"STATUS: {critic_kind}" if critic_kind is not None else None,
        timeout_s=_journal_timeout(deadline),
        final_outcome=final_outcome,
    )
    _report_outcome(name, final_outcome, transport, deadline=deadline)
    return Settlement("\n".join(parts), True)


def _write_review_done(
    name: str,
    *,
    transport: WorkerTransport,
) -> None:
    review_id = state.read_review_id(name)
    out_file = state.read_out(name)
    if not review_id or not out_file or not Path(out_file).is_file():
        return
    if Path(out_file).stat().st_size == 0:
        return
    if not reply.reply_done(state.read_reply_text(name)):
        return
    if _provider_error(name, transport):
        return
    gates.record_review_done(review_id, state.read_model(name), run_root=environment.run_root())


def finish(
    name: str,
    timeout: int,
    *,
    transport: WorkerTransport,
    deadline: float | None = None,
    turn: TurnResult | None = None,
    in_finish: bool = False,
    expected_ask_id: str | None = None,
) -> str:
    directory = environment.run_dir()
    verify.raise_if_cancelled()
    effective_deadline = time.monotonic() + timeout / 1000.0 if deadline is None else deadline
    if in_finish:
        state.drain_pending_wait_timeouts(name, directory)
        return settle_ask(
            name,
            timeout,
            transport=transport,
            deadline=effective_deadline,
            turn=turn,
            expected_ask_id=expected_ask_id,
        ).output
    with settle_lock(directory, name):
        verify.raise_if_cancelled()
        state.drain_pending_wait_timeouts(name, directory)
        if state.exists(name, "ask-end"):
            return inspect.print_result(name, transport=transport)
        held_token = _SETTLE_HELD.set(True)
        try:
            result = settle_ask(
                name,
                timeout,
                transport=transport,
                deadline=effective_deadline,
                turn=turn,
                expected_ask_id=expected_ask_id,
            )
        finally:
            _SETTLE_HELD.reset(held_token)
        verify.raise_if_cancelled()
        if not result.settled:
            return result.output
        _write_review_done(name, transport=transport)
        state.write_ask_end(name, int(time.time()))
        return result.output
