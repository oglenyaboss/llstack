from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

from . import brief as briefs
from . import config, gates, herdr, inspect, journal, locks, reply, spawn, state, verify, wt
from . import env as environment
from . import notify as notify_module
from .errors import HdError
from .herdr import HerdrClient, json_field
from .locks import settle_lock
from .zcode_iface import ZCodeAdapter

DEFAULT_TIMEOUT_MS = 600000
AUTOFIX_LIMIT = 2
CODEX_DIALOG = re.compile(r"hooks? needs? review|trust this folder\?", re.IGNORECASE)
READONLY_ROLES = ("reviewer", "scout", "advisor")
REPLY_SETTLE_DELAYS_S: tuple[float, ...] = (0.05, 0.1, 0.15, 0.2)


@dataclass(frozen=True)
class Settlement:
    output: str
    settled: bool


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


NOTIFY_ASK_ID = "notify-ask-id"
NOTIFY_GENERATION = "notify-generation"


@dataclass(frozen=True)
class NotifyIdentity:
    ask_id: str
    generation: int | None
    pane: str = ""


def _safe_notify_id(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._:-]", "-", value)[:128].strip("-._:")
    if not cleaned or not cleaned[0].isalnum():
        cleaned = f"ask-{cleaned}"
    return cleaned[:128]


def _notify_session() -> str:
    return environment.pane_id()


def _generation_of(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return None


def _notify_generation(session: str, *, bootstrap: bool) -> int | None:
    try:
        snapshot = notify_module.status(session)
        generation = _generation_of(
            snapshot.get("generation") if isinstance(snapshot, dict) else None
        )
        if generation is not None:
            return generation
        if not bootstrap:
            return None
        started = notify_module.start(session, expected_generation=0)
        if started.get("accepted") is True:
            return _generation_of(started.get("generation"))
        snapshot = notify_module.status(session)
        return _generation_of(snapshot.get("generation") if isinstance(snapshot, dict) else None)
    except Exception:
        return None


def _notify_emit(event: Mapping[str, Any]) -> dict[str, Any] | None:
    try:
        result = notify_module.emit(event, delivery=False)
    except Exception:
        return None
    if not isinstance(result, dict):
        return None
    if (
        result.get("accepted") is True
        and event.get("source") == "lead"
        and event.get("kind") in ("progress", "close")
    ):
        snapshot = result.get("snapshot")
        if isinstance(snapshot, Mapping):
            try:
                from . import delivery as delivery_module

                adapter = delivery_module.create_delivery_adapter()
                if adapter.enabled:
                    handle = adapter.publish_progress(snapshot)
                    handle.wait(10.0)
            except Exception:
                pass
    return result


def _notify_stored_generation(name: str) -> int | None:
    value = state.read(name, NOTIFY_GENERATION)
    return int(value) if value.strip().isdigit() and int(value) >= 1 else None


def _notify_origin_generation(session: str, ask_id: str) -> int | None:
    try:
        snapshot = notify_module.status(session)
    except Exception:
        return None
    asks = snapshot.get("asks") if isinstance(snapshot, dict) else None
    if not isinstance(asks, list):
        return None
    for ask in asks:
        if isinstance(ask, dict) and str(ask.get("ask_id") or "") == ask_id:
            origin = ask.get("origin_generation")
            if isinstance(origin, int) and not isinstance(origin, bool) and origin >= 1:
                return origin
    return None


def notify_role_phase(name: str) -> str:
    return "reviewing" if state.read_role(name) == "reviewer" else "working"


def notify_wait_phase(name: str) -> str:
    return "reviewing" if state.read_role(name) == "reviewer" else "waiting"


def _notify_pane(name: str, client: HerdrClient | None, zcode: ZCodeAdapter | None) -> str:
    pane = state.read(name, "pane")
    if pane:
        return _safe_notify_id(pane)
    if client is None or zcode is None:
        return ""
    try:
        return _safe_notify_id(_agent_pane(name, client, zcode))
    except Exception:
        return ""


def _notify_target(name: str) -> str:
    target = environment.target(name)
    return _safe_notify_id(target) if target else ""


def _notify_event(session: str, generation: int, kind: str, **extra: Any) -> dict[str, Any]:
    event: dict[str, Any] = {
        "v": 1,
        "session": session,
        "generation": generation,
        "id": uuid.uuid4().hex,
        "source": "lead",
        "kind": kind,
    }
    event.update(extra)
    return event


def capture_notify_identity(
    name: str,
    *,
    client: HerdrClient | None = None,
    zcode: ZCodeAdapter | None = None,
) -> NotifyIdentity | None:
    ask_id = state.read(name, NOTIFY_ASK_ID)
    if not ask_id:
        return None
    return NotifyIdentity(
        ask_id=ask_id,
        generation=_notify_stored_generation(name),
        pane=_notify_pane(name, client, zcode),
    )


def publish_notify_progress(
    name: str,
    phase: str | None = None,
    *,
    client: HerdrClient | None = None,
    zcode: ZCodeAdapter | None = None,
    notify_identity: NotifyIdentity | None = None,
    rework_round: int | None = None,
    rework_limit: int | None = None,
) -> None:
    session = _notify_session()
    identity = notify_identity or capture_notify_identity(name, client=client, zcode=zcode)
    if not session or identity is None:
        return
    for _attempt in range(2):
        generation = _notify_generation(session, bootstrap=False)
        if generation is None:
            return
        extra: dict[str, Any] = {
            "ask_id": identity.ask_id,
            "phase": phase or notify_role_phase(name),
        }
        pane = identity.pane or _notify_pane(name, client, zcode)
        if pane:
            extra["pane"] = pane
        target = _notify_target(name)
        if target:
            extra["target"] = target
        if rework_round is not None and rework_limit is not None:
            extra["rework_round"] = rework_round
            extra["rework_limit"] = rework_limit
        result = _notify_emit(_notify_event(session, generation, "progress", **extra))
        if (
            result is None
            or result.get("accepted") is True
            or result.get("reason") != "stale_generation"
        ):
            return


def publish_notify_close(
    name: str,
    *,
    client: HerdrClient | None = None,
    zcode: ZCodeAdapter | None = None,
    notify_identity: NotifyIdentity | None,
) -> None:
    _ = client, zcode
    session = _notify_session()
    identity = notify_identity
    if not session or identity is None:
        return
    for _attempt in range(2):
        generation = (
            _notify_origin_generation(session, identity.ask_id)
            or identity.generation
            or _notify_generation(session, bootstrap=False)
        )
        if generation is None:
            return
        result = _notify_emit(_notify_event(session, generation, "close", ask_id=identity.ask_id))
        if (
            result is None
            or result.get("accepted") is True
            or result.get("reason") != "stale_generation"
        ):
            return


def begin_notify_ask(
    name: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> None:
    session = _notify_session()
    if not session:
        return
    ask_id = _safe_notify_id(f"ask-{uuid.uuid4().hex}-{name}")
    state.write(name, NOTIFY_ASK_ID, ask_id)
    generation = _notify_generation(session, bootstrap=True)
    state.write(name, NOTIFY_GENERATION, str(generation or 0))
    identity = NotifyIdentity(
        ask_id=ask_id,
        generation=generation,
        pane=_notify_pane(name, client, zcode),
    )
    publish_notify_progress(name, client=client, zcode=zcode, notify_identity=identity)


def _kind(name: str) -> str:
    return state.read_kind(name)


def _agent_status(name: str, client: HerdrClient) -> str:
    completed = client.agent_get(state.agent_target(name))
    value = json_field(completed, "result", "agent", "agent_status")
    return value if isinstance(value, str) else ""


def _alive_name(client: HerdrClient) -> Callable[[str], bool]:
    def alive(name: str) -> bool:
        return client.agent_get(state.agent_target(name)).returncode == 0

    return alive


def _alive_target(client: HerdrClient) -> Callable[[str], bool]:
    def alive(target: str) -> bool:
        return client.agent_get(target).returncode == 0

    return alive


def _session_entries(name: str, client: HerdrClient) -> list[str]:
    session = state.agent_session(name, client)
    if not session or not Path(session).is_file():
        raise HdError(f"no session file for {name}")
    mark = reply.read_mark_file(state.path(name, "mark"))
    return reply.new_entries(session, mark)


def _reply_text(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if _kind(name) == "zcode":
        return zcode.reply_text(name)
    return reply.reply_text(_session_entries(name, client), _kind(name))


def _provider_error(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if _kind(name) == "zcode":
        return zcode.provider_error(name)
    return reply.provider_error(_session_entries(name, client), _kind(name))


def _provider_errors(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> list[str]:
    kind = _kind(name)
    if kind == "zcode":
        return []
    session = state.agent_session(name, client)
    if not session or not Path(session).is_file():
        return []
    return reply.provider_errors(_session_entries(name, client), kind)


def _reply_ts(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> int:
    kind = _kind(name)
    if kind == "zcode":
        reader = getattr(zcode, "reply_ts", None)
        replied = reader(name) if callable(reader) else None
        return replied if isinstance(replied, int) else int(time.time())
    session = state.agent_session(name, client)
    if not session or not Path(session).is_file():
        return int(time.time())
    replied = reply.reply_ts(_session_entries(name, client), kind)
    return replied if replied is not None else int(time.time())


def _error_ts(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> int:
    kind = _kind(name)
    if kind == "zcode":
        return int(time.time())
    session = state.agent_session(name, client)
    if not session or not Path(session).is_file():
        return int(time.time())
    failed = reply.error_ts(_session_entries(name, client), kind)
    return failed if failed is not None else int(time.time())


def _close_turn_model_time(name: str, ended: int) -> None:
    turn_start = state.read_turn_start(name)
    if turn_start is None:
        return
    state.write_model_s(name, state.read_model_s(name) + max(0, ended - turn_start))
    state.remove(name, "turn-start")


def _ctx(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if _kind(name) == "zcode":
        return zcode.ctx(name)
    return state.agent_ctx(name, client)


def _screen_tail(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    return inspect.screen_tail(name, client=client, zcode=zcode)


def _elapsed(name: str) -> str:
    start = state.read_ask_start(name)
    if start is None:
        return ""
    seconds = max(0, int(time.time()) - start)
    if seconds < 60:
        return f"{seconds}s"
    return f"{seconds // 60}m{seconds % 60}s"


def still_working(
    name: str,
    note: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    notify_identity: NotifyIdentity | None = None,
) -> str:
    publish_notify_progress(
        name,
        notify_wait_phase(name),
        client=client,
        zcode=zcode,
        notify_identity=notify_identity,
    )
    lines = [
        "STATUS: still_working",
        f"ctx={_ctx(name, client, zcode)} elapsed={_elapsed(name)}",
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


def _close_failed_dispatch(name: str, notify_identity: NotifyIdentity | None) -> None:
    if notify_identity is None or state.read(name, NOTIFY_ASK_ID) == notify_identity.ask_id:
        state.close_ask(name)
    publish_notify_close(name, notify_identity=notify_identity)


def _dispatch_prompt(
    name: str,
    message: str,
    timeout: int,
    tag: str,
    no_wait: bool,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    notify_identity: NotifyIdentity | None = None,
) -> tuple[int, str]:
    if _kind(name) == "zcode":
        identity = notify_identity or capture_notify_identity(name, client=client, zcode=zcode)
        try:
            return 0, zcode.dispatch_prompt(
                name, message, timeout_ms=timeout, tag=tag, no_wait=no_wait
            )
        except HdError:
            _close_failed_dispatch(name, identity)
            raise
    if no_wait:
        response = client.agent_prompt(
            state.agent_target(name),
            message,
            wait=True,
            until=("working", "blocked"),
            timeout_ms=5000,
        )
    else:
        response = client.agent_prompt(
            state.agent_target(name),
            message,
            wait=True,
            timeout_ms=timeout,
        )
    return response.returncode, response.stdout + response.stderr


def _dispatch_error(
    name: str, output: str, code: int, notify_identity: NotifyIdentity | None = None
) -> NoReturn:
    _close_failed_dispatch(name, notify_identity)
    raise HdError(output.strip() or f"could not prompt {name} (exit {code})")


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
        restored = verify.restore_red(herdr.tree_root(cwd), red)
    return [f"hd: restored {restored} files from an interrupted red run"]


def _read_brief_file(value: str) -> str:
    target = value[1:]
    try:
        return Path(target).read_text(encoding="utf-8").rstrip("\n")
    except OSError as error:
        raise HdError(f"cannot read brief {target}: {error.strerror or error}") from None


def _parse_ask_arguments(arguments: Sequence[str]) -> tuple[str, str, int, bool]:
    if len(arguments) < 2 or not arguments[0] or not arguments[1]:
        _usage()
    name = arguments[0]
    brief = arguments[1]
    timeout = DEFAULT_TIMEOUT_MS
    no_wait = False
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
        else:
            _usage()
    return name, brief, timeout, no_wait


def cmd_ask(arguments: Sequence[str], client: HerdrClient, zcode: ZCodeAdapter) -> str:
    name, brief, timeout, no_wait = _parse_ask_arguments(arguments)
    directory = environment.run_dir()
    prefix: list[str] = []
    brief_from_file = brief.startswith("@")
    if brief_from_file:
        brief = _read_brief_file(brief)
    check = briefs.extract_check(brief)
    red_field = briefs.extract_red(brief)
    role = state.read_role(name) or "unknown"
    if name == "sk" and client.agent_get(state.agent_target(name)).returncode != 0:
        prefix.append(spawn.cmd_spawn(name, "sidekick", client=client, zcode=zcode))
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

    status = _agent_status(name, client)
    if status not in ("idle", "done"):
        raise HdError(f"{name} is {status}, not ready for input")

    if _kind(name) == "codex":
        pane = json_field(client.agent_get(state.agent_target(name)), "result", "agent", "pane_id")
        if isinstance(pane, str) and pane:
            screen = client.pane_read(pane, source="visible")
            if screen.returncode == 0 and CODEX_DIALOG.search(screen.stdout):
                kept = [line for line in screen.stdout.splitlines() if line.strip()]
                blocked = [
                    "STATUS: blocked_ui",
                    f"codex shows a startup dialog in pane {pane}; answer it there once the"
                    " user agrees, then hd ask again",
                    *kept[-15:],
                ]
                return "\n".join([*prefix, *blocked])

    if _kind(name) == "zcode" and zcode.in_flight(name):
        raise HdError(f"{name} has an ask in flight; continue with: hd wait {name}")

    cwd = state.read_cwd(name)
    prefix.extend(_restore_interrupted_red(name, cwd))
    seq = len(list(directory.glob(f"{name}-*.md"))) + 1
    if briefs.should_validate_worker_brief(
        role,
        brief,
        brief_from_file=brief_from_file,
        already_validated=state.brief_validated(name),
    ):
        try:
            briefs.validate_worker_brief(brief, check)
        except HdError as error:
            reasons = [
                line.strip()
                for line in str(error).splitlines()
                if line.strip() and line.strip() != "Fix the brief per skills/brief/SKILL.md."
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
            alive=_alive_name(client),
            status=lambda agent_name: _agent_status(agent_name, client),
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
            root = str(herdr.tree_root(cwd))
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
                    alive=_alive_target(client),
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
        state.remove(name, "ask-end")
        state.remove(name, "submit-ts")
        state.remove(name, "turn-start")
        state.remove(name, "reply-ts")
        state.remove(name, "model-s")
        state.remove(name, "gates-s")
        state.remove(name, "provider-errors")
        state.remove(name, "archived-provider-errors")
        state.remove(name, "check-exit")
        state.remove(name, "check-out")
        state.clear_critic_disposition(name)
        state.clear_critic_state(name)
        if role != "worker":
            _clear_red_artifacts(name)
        state.touch_brief_validated(name)

    out = directory / f"{name}-{seq:02d}.md"
    session = state.agent_session(name, client)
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
    state.write_red_cmd(name, red_field if red_field and not briefs.is_red_skip(red_field) else "")
    state.write_scope(name, briefs.extract_scope_paths(brief))
    try:
        tree = herdr.snapshot_tree(cwd)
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
    begin_notify_ask(name, client=client, zcode=zcode)
    identity = capture_notify_identity(name, client=client, zcode=zcode)
    message = _ask_message(brief, str(out))
    code, result = _dispatch_prompt(
        name,
        message,
        timeout,
        out.name,
        no_wait,
        client=client,
        zcode=zcode,
        notify_identity=identity,
    )
    if code != 0:
        if no_wait:
            if "timeout" in result or "agent_prompt_stalled" in result:
                publish_notify_progress(
                    name,
                    notify_wait_phase(name),
                    client=client,
                    zcode=zcode,
                    notify_identity=identity,
                )
                raise HdError(result.strip() or f"could not confirm start for {name} (exit {code})")
            _dispatch_error(name, result, code, notify_identity=identity)
        if "timeout" in result:
            return "\n".join(
                [
                    *prefix,
                    still_working(
                        name,
                        "has not finished",
                        client=client,
                        zcode=zcode,
                        notify_identity=identity,
                    ),
                ]
            )
        _dispatch_error(name, result, code, notify_identity=identity)
    if _kind(name) == "zcode" and result == "timeout":
        return "\n".join(
            [
                *prefix,
                still_working(
                    name,
                    "has not finished",
                    client=client,
                    zcode=zcode,
                    notify_identity=identity,
                ),
            ]
        )
    if no_wait:
        return "\n".join([*prefix, f"asked {name}"])
    return "\n".join([*prefix, finish(name, timeout, client=client, zcode=zcode)])


def _fallback_ready(name: str) -> bool:
    out = state.path(name, "out")
    if not out.is_file() or out.stat().st_size == 0:
        return False
    try:
        entries = json.loads(state.read_fallback(name) or "[]")
    except json.JSONDecodeError:
        return False
    return isinstance(entries, list) and len(entries) > 0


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


def _agent_pane(name: str, client: HerdrClient, zcode: ZCodeAdapter) -> str:
    if _kind(name) == "zcode":
        return zcode.pane(name)
    value = json_field(client.agent_get(state.agent_target(name)), "result", "agent", "pane_id")
    return value if isinstance(value, str) else ""


def _fallback_switch_inner(
    name: str,
    error: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> str:
    directory = environment.run_dir()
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
    old = state.read_model(name)
    out = state.read_out(name)
    pane = _agent_pane(name, client, zcode)
    if pane:
        closed = client.pane_close(pane)
        if closed.returncode != 0:
            raise HdError(closed.stderr.strip() or f"could not close pane {pane} for {name}")
    state.append_tried(name, old)
    count = len(state.read_tried(name))
    if _kind(name) == "zcode":
        log_dir = Path(zcode.log_dir(name))
        if log_dir.is_dir():
            moved = directory / f"{name}.zcode-log-{count}"
            log_dir.rename(moved)
            error = error.replace(str(log_dir), str(moved))
    line = f"--- fallback: {old} → {model}: {error}"
    state.write_tried_errors(name, [*state.read_tried_errors(name), error.replace("\n", " ")])
    spawn.cmd_spawn(
        name,
        state.read(name, "slot") or state.read_role(name),
        client=client,
        zcode=zcode,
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
    return line


def _fallback_switch(
    name: str,
    error: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> str:
    from . import wt

    with wt.admission(state.read_cwd(name)):
        return _fallback_switch_inner(name, error, client=client, zcode=zcode)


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


def _answer_turn(
    name: str,
    message: str,
    timeout: int,
    tag: str,
    note: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    notify_identity: NotifyIdentity | None = None,
) -> Settlement:
    identity = notify_identity or capture_notify_identity(name, client=client, zcode=zcode)
    code, result = _dispatch_prompt(
        name, message, timeout, tag, False, client=client, zcode=zcode, notify_identity=identity
    )
    if _kind(name) == "zcode":
        marker = zcode.exit_marker(name)
        if marker and Path(marker).is_file():
            return Settlement(zcode.print_exit(name), True)
        if code != 0 or result == "timeout":
            return Settlement(
                still_working(name, note, client=client, zcode=zcode, notify_identity=identity),
                False,
            )
    elif code != 0:
        if "timeout" in result:
            return Settlement(
                still_working(name, note, client=client, zcode=zcode, notify_identity=identity),
                False,
            )
        _dispatch_error(name, result, code, notify_identity=identity)
    return settle_ask(name, timeout, client=client, zcode=zcode, notify_identity=identity)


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
    client: HerdrClient,
    zcode: ZCodeAdapter,
    notify_identity: NotifyIdentity | None = None,
) -> Settlement:
    verify.raise_if_cancelled()
    identity = notify_identity or capture_notify_identity(name, client=client, zcode=zcode)
    directory = environment.run_dir()
    kind = _kind(name)
    state_value = ""
    if kind == "zcode":
        state_value = zcode.settled_state(name)
        if state_value == "cancelled":
            publish_notify_progress(
                name, "working", client=client, zcode=zcode, notify_identity=identity
            )
            return Settlement(
                "STATUS: cancelled\n--- screen tail:\n" + _screen_tail(name, client, zcode),
                True,
            )
        marker = zcode.exit_marker(name)
        if state_value != "completed" and marker and Path(marker).is_file():
            return Settlement(zcode.print_exit(name), True)
    status = "" if kind == "zcode" and state_value == "completed" else _agent_status(name, client)
    if status == "blocked":
        publish_notify_progress(
            name, "blocked", client=client, zcode=zcode, notify_identity=identity
        )
        return Settlement(
            "STATUS: blocked_ui\n--- screen tail:\n" + _screen_tail(name, client, zcode),
            True,
        )
    text = _reply_text(name, client, zcode)
    error = _provider_error(name, client, zcode)
    if kind != "zcode" and not text and not error:
        for delay in REPLY_SETTLE_DELAYS_S:
            time.sleep(delay)
            text = _reply_text(name, client, zcode)
            error = _provider_error(name, client, zcode)
            if text or error:
                break
    if error:
        if state.retried(name):
            skip = ""
            if _fallback_ready(name):
                skip = _fallback_refusal(name)
                if not skip:
                    message = _fallback_message(name)
                    if kind == "zcode":
                        archived_errors = [reply.sanitize_provider_error(error)]
                    else:
                        archived_errors = [
                            reply.sanitize_provider_error(item)
                            for item in _provider_errors(name, client, zcode)
                        ]
                    failed_at = _error_ts(name, client, zcode)
                    line = _fallback_switch(name, error, client=client, zcode=zcode)
                    if kind == "zcode":
                        tried_errors = state.read_tried_errors(name)
                        if tried_errors:
                            archived_errors = [reply.sanitize_provider_error(tried_errors[-1])]
                    state.append_archived_provider_errors(name, archived_errors)
                    _close_turn_model_time(name, failed_at)
                    state.write_turn_start(name, int(time.time()))
                    if identity is not None:
                        identity = NotifyIdentity(
                            ask_id=identity.ask_id,
                            generation=identity.generation,
                            pane=_notify_pane(name, client, zcode),
                        )
                    publish_notify_progress(
                        name, client=client, zcode=zcode, notify_identity=identity
                    )
                    result = _answer_turn(
                        name,
                        message,
                        timeout,
                        "fallback",
                        "moved to a fallback model",
                        client=client,
                        zcode=zcode,
                        notify_identity=identity,
                    )
                    return Settlement("\n".join([line, result.output]), result.settled)
            lines = [
                "STATUS: provider_error",
                f"{error} (already retried once; check the working tree, then re-ask or re-brief)",
                f"agent={kind} model={state.read_model(name)}",
                f"models tried: {state.tried_text(name)}",
            ]
            if skip:
                lines.append(skip)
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
                if not critic_base:
                    critic_kind_p = "inconclusive"
                    critic_reason_p = "missing base snapshot"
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
                    state.remove(name, "changed")
                    state.remove(name, "outside")
                else:
                    try:
                        critic_changed = verify.diff_changed_strict(critic_cwd, critic_base)
                    except HdError as diff_error_p:
                        critic_kind_p = "inconclusive"
                        critic_reason_p = str(diff_error_p)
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
                        else:
                            if fingerprint_start is None:
                                critic_kind_p = "inconclusive"
                                critic_reason_p = "missing critic state snapshot"
                if critic_kind_p is None and critic_changed:
                    critic_kind_p = "invalid"
                    critic_reason_p = f"{len(critic_changed)} file(s) changed during ui-critic ask"
                if (
                    critic_kind_p is None
                    and fingerprint_start is not None
                    and fingerprint_cur_p is not None
                    and fingerprint_cur_p != fingerprint_start
                ):
                    critic_kind_p = "invalid"
                    critic_reason_p = "ui-critic modified git index or submodule state"
                if critic_kind_p is not None:
                    if not critic_scope:
                        critic_scope = f"--- scope: unverifiable ({critic_reason_p})"
                    lines[0] = "STATUS: failed"
                    lines.append(critic_scope)
                    lines.append(f"--- critic: {critic_kind_p} ({critic_reason_p})")
                    state.write_critic_disposition(name, critic_kind_p, critic_reason_p)
                else:
                    state.write_critic_disposition(name, "provider_error", error)
                archived_p = state.read_archived_provider_errors(name)
                session_p = [] if kind == "zcode" else _provider_errors(name, client, zcode)
                state.write_provider_errors(
                    name,
                    [
                        *archived_p,
                        *[reply.sanitize_provider_error(item) for item in session_p],
                    ],
                )
                journal.journal_ask(
                    name,
                    None,
                    run_dir=directory,
                    run_root=environment.run_root(),
                    reply=text,
                    ctx=_ctx(name, client, zcode),
                    status_override=(
                        f"STATUS: {critic_kind_p}"
                        if critic_kind_p is not None
                        else "STATUS: provider_error"
                    ),
                )
            publish_notify_progress(
                name, "working", client=client, zcode=zcode, notify_identity=identity
            )
            return Settlement("\n".join(lines), True)
        state.touch_retried(name)
        _close_turn_model_time(name, _error_ts(name, client, zcode))
        if kind == "zcode":
            state.append_archived_provider_errors(name, [reply.sanitize_provider_error(error)])
        state.write_turn_start(name, int(time.time()))
        publish_notify_progress(
            name, "reworking", client=client, zcode=zcode, notify_identity=identity
        )
        return _answer_turn(
            name,
            "Previous turn died on a provider error"
            f" ({error}). Continue the same task from where you stopped, then end with the"
            " report envelope.",
            timeout,
            "retry",
            "was retried after a provider error",
            client=client,
            zcode=zcode,
            notify_identity=identity,
        )
    archived_errors = state.read_archived_provider_errors(name)
    if text:
        replied = _reply_ts(name, client, zcode)
        state.write_reply_ts(name, replied)
        _close_turn_model_time(name, replied)
    session_errors = [] if kind == "zcode" else _provider_errors(name, client, zcode)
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
    publish_notify_progress(name, "verifying", client=client, zcode=zcode, notify_identity=identity)
    gate_start = int(time.time())
    if check and role != "ui-critic":
        check_rc_value, check_out = verify.run_check(
            check, cwd=cwd, run_dir=directory, name=name, env=check_env
        )
        block_lines = [f"--- check: {check}", f"exit={check_rc_value}"]
        tail = "\n".join(check_out.rstrip("\n").splitlines()[-20:])
        if tail:
            block_lines.append(tail)
        check_block = "\n".join(block_lines)
    else:
        state.remove(name, "check-exit")

    changed = state.read_lines(name, "changed")
    outside: list[str] = []
    scope_block = ""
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
            try:
                changed = verify.diff_changed_strict(cwd, base)
            except HdError as error:
                diff_error = str(error)
                changed = []
                outside = []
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
            else:
                if fingerprint_start is None:
                    fingerprint_error = "missing critic state snapshot"
        critic_failure: tuple[str, str] | None = None
        if reply.reply_done(text) and not payload_ok:
            critic_failure = ("invalid", "OUTPUT_FILE is missing or empty")
        elif not base:
            critic_failure = ("inconclusive", "missing base snapshot")
        elif not start_head or not critic_cur_head or start_head != critic_cur_head:
            if start_head and critic_cur_head:
                head_reason = f"HEAD moved ({start_head[:7]}..{critic_cur_head[:7]})"
            else:
                head_reason = "missing or moved HEAD"
            critic_failure = ("inconclusive", head_reason)
        elif diff_error is not None:
            critic_failure = ("inconclusive", diff_error)
        elif fingerprint_error is not None:
            critic_failure = ("inconclusive", fingerprint_error)
        elif changed:
            critic_failure = (
                "invalid",
                f"{len(changed)} file(s) changed during ui-critic ask",
            )
        elif (
            fingerprint_start is not None
            and fingerprint_cur is not None
            and fingerprint_cur != fingerprint_start
        ):
            critic_failure = ("invalid", "ui-critic modified git index or submodule state")
        if critic_failure is not None:
            critic_kind, critic_reason = critic_failure
            state.write_critic_disposition(name, critic_kind, critic_reason)
            critic_block = f"--- critic: {critic_kind} ({critic_reason})"
            if not scope_block:
                scope_block = f"--- scope: unverifiable ({critic_reason})"
    elif base and role == "designer":
        designer_scope = state.read_scope(name)
        try:
            changed = verify.diff_changed_strict(cwd, base)
        except HdError as error:
            designer_unverifiable_reason = str(error)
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
            scope_block = f"--- scope: unverifiable ({designer_unverifiable_reason})"

    others = gates.run_concurrent(name, run_dir=directory, cwd=cwd, alive=_alive_name(client))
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
        claims = verify.run_claims(
            Path(out_path).read_text(encoding="utf-8", errors="replace"),
            cwd=cwd,
            claims_path=claims_path,
        )
        claims_block = _claims_block(claims)

    red_block = ""
    red_files: list[str] = []
    _tests, red_files = verify.red_candidates(changed)
    red_rc: int | None = None
    if role in ("ui-critic", "designer"):
        _clear_red_artifacts(name)
    try:
        if role not in ("ui-critic", "designer"):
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
                out_path=directory / f"{name}.red-out",
                exit_path=directory / f"{name}.red-exit",
            )
    except HdError as red_error:
        (directory / f"{name}.red-exit").unlink(missing_ok=True)
        red_block = f"--- red: error exit=1\nhd: {red_error}"
    if red_rc is not None:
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
        state.write_autofix(name, rounds)
        publish_notify_progress(
            name,
            "reworking",
            client=client,
            zcode=zcode,
            notify_identity=identity,
            rework_round=rounds,
            rework_limit=AUTOFIX_LIMIT,
        )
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
        state.write_lines(
            name,
            "autofix-reasons",
            [*existing_reasons, *[key for key in details if key not in existing_reasons]],
        )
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
        state.remove(name, "reply-ts")
        state.write_turn_start(name, int(time.time()))
        code, dispatch_output = _dispatch_prompt(
            name,
            message,
            timeout,
            "autofix",
            False,
            client=client,
            zcode=zcode,
            notify_identity=identity,
        )
        if kind == "zcode":
            marker = zcode.exit_marker(name)
            if marker and Path(marker).is_file():
                return Settlement("\n".join([output, zcode.print_exit(name)]), True)
            if dispatch_output == "timeout":
                return Settlement(
                    "\n".join(
                        [
                            output,
                            still_working(
                                name,
                                "was sent an autofix round",
                                client=client,
                                zcode=zcode,
                                notify_identity=identity,
                            ),
                        ]
                    ),
                    False,
                )
            if code != 0:
                sys.stdout.write(output + "\n")
                sys.stdout.flush()
                _dispatch_error(name, dispatch_output, code, notify_identity=identity)
        elif code != 0:
            if "timeout" in dispatch_output:
                return Settlement(
                    "\n".join(
                        [
                            output,
                            still_working(
                                name,
                                "was sent an autofix round",
                                client=client,
                                zcode=zcode,
                                notify_identity=identity,
                            ),
                        ]
                    ),
                    False,
                )
            sys.stdout.write(output + "\n")
            sys.stdout.flush()
            _dispatch_error(name, dispatch_output, code, notify_identity=identity)
        settled = settle_ask(name, timeout, client=client, zcode=zcode, notify_identity=identity)
        return Settlement("\n".join([output, settled.output]), settled.settled)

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
    result_text = inspect.print_result(name, client=client, zcode=zcode, show_unsettled=False)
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
    verify.raise_if_cancelled()
    publish_notify_progress(
        name,
        "needs_decision" if reply.reply_needs_decision(text) else "working",
        client=client,
        zcode=zcode,
        notify_identity=identity,
    )
    journal.journal_ask(
        name,
        claims,
        run_dir=directory,
        run_root=environment.run_root(),
        reply=text,
        ctx=_ctx(name, client, zcode),
        now=datetime.fromtimestamp(gate_end).astimezone(),
        status_override=f"STATUS: {critic_kind}" if critic_kind is not None else None,
    )
    return Settlement("\n".join(parts), True)


def _write_review_done(
    name: str,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
) -> None:
    review_id = state.read_review_id(name)
    out_file = state.read_out(name)
    if not review_id or not out_file or not Path(out_file).is_file():
        return
    if Path(out_file).stat().st_size == 0:
        return
    if not reply.reply_done(_reply_text(name, client, zcode)):
        return
    if _provider_error(name, client, zcode):
        return
    gates.record_review_done(review_id, state.read_model(name), run_root=environment.run_root())


def finish(
    name: str,
    timeout: int,
    *,
    client: HerdrClient,
    zcode: ZCodeAdapter,
    in_finish: bool = False,
) -> str:
    directory = environment.run_dir()
    verify.raise_if_cancelled()
    identity = capture_notify_identity(name, client=client, zcode=zcode)
    if in_finish:
        settled = settle_ask(name, timeout, client=client, zcode=zcode, notify_identity=identity)
        verify.raise_if_cancelled()
        if settled.settled and _agent_status(name, client) != "blocked":
            publish_notify_close(name, client=client, zcode=zcode, notify_identity=identity)
        return settled.output
    with settle_lock(directory, name):
        verify.raise_if_cancelled()
        if state.exists(name, "ask-end"):
            return inspect.print_result(name, client=client, zcode=zcode)
        result = settle_ask(name, timeout, client=client, zcode=zcode, notify_identity=identity)
        verify.raise_if_cancelled()
        if not result.settled:
            return result.output
        _write_review_done(name, client=client, zcode=zcode)
        if _agent_status(name, client) != "blocked":
            state.write_ask_end(name, int(time.time()))
            publish_notify_close(name, client=client, zcode=zcode, notify_identity=identity)
        else:
            publish_notify_progress(
                name, "blocked", client=client, zcode=zcode, notify_identity=identity
            )
        return result.output
