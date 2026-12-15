from __future__ import annotations

import contextlib
import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from . import env as environment
from . import locks
from .errors import HdError
from .herdr import HerdrClient

COMMAND_TIMEOUT_S = 10.0
SHEPRD_TIMEOUT_S = 5.0


class _Created(NamedTuple):
    workspace: str
    pane_id: str
    terminal_id: str
    tab_id: str


def _fail(message: str) -> HdError:
    return HdError(f"isolated placement: {message}")


def _valid_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value or value != value.strip():
        return None
    if any(character.isspace() for character in value):
        return None
    return value


def isolate_enabled(env: Mapping[str, str] | None = None) -> bool:
    value = environment.environment(env).get("HD_ISOLATE_WORKERS", "").strip()
    if value in ("", "0"):
        return False
    if value == "1":
        return True
    raise _fail("HD_ISOLATE_WORKERS must be 1, 0, or unset")


def _run_sheprd(argv: Sequence[str], workspace_id: str) -> subprocess.CompletedProcess[str]:
    child_env = dict(os.environ)
    child_env["HERDR_WORKSPACE_ID"] = workspace_id
    child_env.pop("HC_TERMINAL_ID", None)
    return subprocess.run(
        ["sheprd", *argv],
        capture_output=True,
        text=True,
        timeout=SHEPRD_TIMEOUT_S,
        env=child_env,
        shell=False,
    )


def _sheprd_payload(argv: Sequence[str], workspace_id: str) -> dict[str, Any]:
    try:
        completed = _run_sheprd(argv, workspace_id)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise _fail("sheprd command failed") from None
    if completed.returncode != 0:
        raise _fail("sheprd command failed")
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        raise _fail("sheprd returned malformed data") from None
    if not isinstance(payload, dict):
        raise _fail("sheprd returned malformed data")
    return payload


def _status_tuple(payload: dict[str, Any]) -> tuple[bool, bool]:
    if "error" in payload or payload.get("backend") != "herdr":
        raise _fail("sheprd status is not herdr")
    muted = payload.get("muted")
    host_muted = payload.get("host_muted")
    if not isinstance(muted, bool) or not isinstance(host_muted, bool):
        raise _fail("sheprd status is ambiguous")
    return (muted, host_muted)


def _sheprd_status(workspace_id: str) -> tuple[bool, bool]:
    return _status_tuple(_sheprd_payload(["worktree", "status", "--json"], workspace_id))


def _sheprd_mute(workspace_id: str) -> None:
    if not _status_tuple(_sheprd_payload(["worktree", "mute", "--json"], workspace_id))[0]:
        raise _fail("sheprd mute did not take effect")


def _result_payload(completed: subprocess.CompletedProcess[str], message: str) -> dict[str, Any]:
    if completed.returncode != 0:
        raise _fail(message)
    try:
        payload = json.loads(completed.stdout)
    except ValueError:
        raise _fail(message) from None
    if not isinstance(payload, dict):
        raise _fail(message)
    result = payload.get("result")
    if not isinstance(result, dict):
        raise _fail(message)
    return result


def _panes(client: HerdrClient, workspace: str) -> list[dict[str, Any]]:
    try:
        completed = client.pane_list(workspace, timeout=COMMAND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise _fail("pane list failed") from None
    panes = _result_payload(completed, "pane list failed").get("panes")
    if not isinstance(panes, list) or not all(isinstance(pane, dict) for pane in panes):
        raise _fail("pane list failed")
    return panes


def _workspace_ids(client: HerdrClient) -> list[str]:
    try:
        completed = client.workspace_list(timeout=COMMAND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise _fail("workspace list failed") from None
    entries = _result_payload(completed, "workspace list failed").get("workspaces")
    if not isinstance(entries, list):
        raise _fail("workspace list failed")
    identifiers: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise _fail("workspace list failed")
        identifier = _valid_id(entry.get("workspace_id"))
        if identifier is None:
            raise _fail("workspace list failed")
        identifiers.append(identifier)
    if len(set(identifiers)) != len(identifiers):
        raise _fail("workspace list is ambiguous")
    return identifiers


def _live_created(panes: list[dict[str, Any]], created: _Created) -> dict[str, Any] | None:
    matches = [pane for pane in panes if pane.get("pane_id") == created.pane_id]
    if len(matches) != 1:
        return None
    pane = matches[0]
    if (
        pane.get("workspace_id") != created.workspace
        or pane.get("terminal_id") != created.terminal_id
        or pane.get("tab_id") != created.tab_id
    ):
        return None
    return pane


def _live_terminals(panes: list[dict[str, Any]], workspace: str, tracked: list[str]) -> list[str]:
    live: list[str] = []
    for terminal_id in tracked:
        matches = [
            pane
            for pane in panes
            if pane.get("terminal_id") == terminal_id
            and pane.get("workspace_id") == workspace
            and _valid_id(pane.get("pane_id")) is not None
        ]
        if len(matches) == 1:
            live.append(terminal_id)
    return live


def _close_verified(client: HerdrClient, created: _Created, lead: tuple[str, str, str]) -> None:
    if created.workspace == lead[0] or created.pane_id == lead[1] or created.terminal_id == lead[2]:
        return
    try:
        panes = _panes(client, created.workspace)
        if _live_created(panes, created) is None:
            return
        client.pane_close(created.pane_id, timeout=COMMAND_TIMEOUT_S)
    except (HdError, OSError, subprocess.SubprocessError, UnicodeError):
        return


def _state_path() -> Path:
    return environment.run_dir() / "isolation" / "state.json"


def _load_state(lead_workspace: str) -> tuple[str, list[str]] | None:
    path = _state_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError):
        raise _fail("saved isolation state is unreadable") from None
    try:
        payload = json.loads(text)
    except ValueError:
        raise _fail("saved isolation state is malformed") from None
    if not isinstance(payload, dict) or set(payload) != {"workspace_id", "terminal_ids"}:
        raise _fail("saved isolation state is malformed")
    workspace = _valid_id(payload.get("workspace_id"))
    terminals = payload.get("terminal_ids")
    if workspace is None:
        raise _fail("saved isolation state is malformed")
    if not isinstance(terminals, list) or not all(
        _valid_id(term) is not None for term in terminals
    ):
        raise _fail("saved isolation state is malformed")
    if workspace == lead_workspace:
        raise _fail("saved isolation state names the lead workspace")
    deduped: list[str] = []
    for terminal in terminals:
        if terminal not in deduped:
            deduped.append(terminal)
    return (workspace, deduped)


def _save_state(workspace: str, terminal_ids: list[str]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {"workspace_id": workspace, "terminal_ids": list(terminal_ids)},
        separators=(",", ":"),
        sort_keys=True,
    )
    temporary = path.with_name(f".state.json.tmp.{os.getpid()}")
    try:
        temporary.write_text(payload + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        with contextlib.suppress(OSError):
            temporary.unlink()
        raise _fail("saved isolation state could not be written") from None


def _lead_identity(client: HerdrClient) -> tuple[str, str, str]:
    source = environment.environment()
    workspace = _valid_id(source.get("HERDR_WORKSPACE_ID"))
    pane_id = _valid_id(source.get("HERDR_PANE_ID"))
    if workspace is None or pane_id is None:
        raise _fail("lead workspace or pane is not set")
    matches = [entry for entry in _panes(client, workspace) if entry.get("pane_id") == pane_id]
    terminal_id = _valid_id(matches[0].get("terminal_id")) if len(matches) == 1 else None
    if len(matches) != 1 or matches[0].get("workspace_id") != workspace or terminal_id is None:
        raise _fail("lead pane does not match the lead workspace")
    return (workspace, pane_id, terminal_id)


def _snapshot_ids(panes: list[dict[str, Any]]) -> tuple[set[str], set[str], set[str]]:
    pane_ids: set[str] = set()
    terminal_ids: set[str] = set()
    tab_ids: set[str] = set()
    for pane in panes:
        for key, target in (
            ("pane_id", pane_ids),
            ("terminal_id", terminal_ids),
            ("tab_id", tab_ids),
        ):
            value = pane.get(key)
            if isinstance(value, str):
                target.add(value)
    return (pane_ids, terminal_ids, tab_ids)


def _parse_created(
    result: dict[str, Any],
    *,
    created_type: str,
    expected_workspace: str | None,
    forbidden_workspaces: frozenset[str],
    snapshot_ids: tuple[set[str], set[str], set[str]],
    lead: tuple[str, str, str],
    message: str,
) -> tuple[_Created, bool]:
    if result.get("type") != created_type:
        raise _fail(message)
    root = result.get("root_pane")
    tab = result.get("tab")
    if not isinstance(root, dict) or not isinstance(tab, dict):
        raise _fail(message)
    workspace = _valid_id(root.get("workspace_id"))
    pane_id = _valid_id(root.get("pane_id"))
    terminal_id = _valid_id(root.get("terminal_id"))
    tab_id = _valid_id(root.get("tab_id"))
    reply_tab_id = _valid_id(tab.get("tab_id"))
    reply_tab_workspace = _valid_id(tab.get("workspace_id"))
    if (
        workspace is None
        or pane_id is None
        or terminal_id is None
        or tab_id is None
        or reply_tab_id is None
        or reply_tab_workspace is None
    ):
        raise _fail(message)
    workspace_focused_ok = True
    if expected_workspace is None:
        workspace_obj = result.get("workspace")
        if (
            not isinstance(workspace_obj, dict)
            or _valid_id(workspace_obj.get("workspace_id")) != workspace
        ):
            raise _fail(message)
        workspace_focused_ok = workspace_obj.get("focused") is False
    elif workspace != expected_workspace:
        raise _fail(message)
    if workspace == lead[0] or workspace in forbidden_workspaces:
        raise _fail(message)
    if reply_tab_workspace != workspace or reply_tab_id != tab_id:
        raise _fail(message)
    if pane_id == lead[1] or terminal_id == lead[2]:
        raise _fail(message)
    snapshot_panes, snapshot_terminals, snapshot_tabs = snapshot_ids
    if pane_id in snapshot_panes or terminal_id in snapshot_terminals or tab_id in snapshot_tabs:
        raise _fail(message)
    focus_ok = root.get("focused") is False and workspace_focused_ok
    if "focused" in tab:
        focus_ok = focus_ok and tab.get("focused") is False
    return (_Created(workspace, pane_id, terminal_id, tab_id), focus_ok)


def _finish_placement(
    client: HerdrClient,
    result: dict[str, Any],
    *,
    created_type: str,
    expected_workspace: str | None,
    forbidden_workspaces: frozenset[str],
    snapshot_ids: tuple[set[str], set[str], set[str]],
    lead: tuple[str, str, str],
    lead_status: tuple[bool, bool],
    fresh: bool,
    tracked_terminals: list[str],
    message: str,
) -> str:
    candidate: _Created | None = None
    try:
        created, focus_ok = _parse_created(
            result,
            created_type=created_type,
            expected_workspace=expected_workspace,
            forbidden_workspaces=forbidden_workspaces,
            snapshot_ids=snapshot_ids,
            lead=lead,
            message=message,
        )
        live = _live_created(_panes(client, created.workspace), created)
        if live is None:
            raise _fail(message)
        candidate = created
        if not focus_ok or live.get("focused") is not False:
            raise _fail(message)
        if fresh:
            _sheprd_status(created.workspace)
            rechecked = _live_created(_panes(client, created.workspace), created)
            if rechecked is None or rechecked.get("focused") is not False:
                raise _fail(message)
            _sheprd_mute(created.workspace)
        if not _sheprd_status(created.workspace)[0]:
            raise _fail("isolated workspace is not muted")
        if _sheprd_status(lead[0]) != lead_status:
            raise _fail("lead mute state changed")
        final_panes = _panes(client, created.workspace)
        entry = _live_created(final_panes, created)
        if entry is None or entry.get("focused") is not False:
            raise _fail(message)
        live_tracked = _live_terminals(final_panes, created.workspace, tracked_terminals)
        if not fresh and not live_tracked:
            raise _fail("isolated workspace ownership lost")
        terminals = list(live_tracked)
        if created.terminal_id not in terminals:
            terminals.append(created.terminal_id)
        _save_state(created.workspace, terminals)
        return created.pane_id
    except HdError:
        if candidate is not None:
            _close_verified(client, candidate, lead)
        raise


def _place_in_existing(
    cwd: str,
    *,
    client: HerdrClient,
    worker_env: Mapping[str, str],
    lead: tuple[str, str, str],
    lead_status: tuple[bool, bool],
    workspace: str,
    tracked_terminals: list[str],
    pre_tab_panes: list[dict[str, Any]],
) -> str:
    try:
        completed = client.tab_create(
            workspace,
            cwd=cwd,
            label=f"agents {Path.cwd().name}",
            env=worker_env,
            no_focus=True,
            timeout=COMMAND_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise _fail("tab create failed") from None
    result = _result_payload(completed, "tab create failed")
    return _finish_placement(
        client,
        result,
        created_type="tab_created",
        expected_workspace=workspace,
        forbidden_workspaces=frozenset(),
        snapshot_ids=_snapshot_ids(pre_tab_panes),
        lead=lead,
        lead_status=lead_status,
        fresh=False,
        tracked_terminals=tracked_terminals,
        message="tab create failed",
    )


def _place_fresh(
    cwd: str,
    *,
    client: HerdrClient,
    worker_env: Mapping[str, str],
    lead: tuple[str, str, str],
    lead_status: tuple[bool, bool],
    pre_create_ids: list[str],
) -> str:
    arguments: list[str] = [
        "workspace",
        "create",
        "--label",
        "hd workers",
        "--cwd",
        cwd,
        "--no-focus",
    ]
    for key in sorted(worker_env):
        arguments += ["--env", f"{key}={worker_env[key]}"]
    try:
        completed = client.run(*arguments, timeout=COMMAND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        raise _fail("workspace create failed") from None
    result = _result_payload(completed, "workspace create failed")
    return _finish_placement(
        client,
        result,
        created_type="workspace_created",
        expected_workspace=None,
        forbidden_workspaces=frozenset(pre_create_ids),
        snapshot_ids=(set(), set(), set()),
        lead=lead,
        lead_status=lead_status,
        fresh=True,
        tracked_terminals=[],
        message="workspace create failed",
    )


def _place_locked(
    cwd: str,
    *,
    client: HerdrClient,
    worker_env: Mapping[str, str],
    lead: tuple[str, str, str],
) -> str:
    lead_status = _sheprd_status(lead[0])
    pre_create_ids = _workspace_ids(client)
    saved = _load_state(lead[0])
    if saved is not None:
        workspace, terminals = saved
        if terminals and workspace in pre_create_ids:
            first_panes = _panes(client, workspace)
            if _live_terminals(first_panes, workspace, terminals):
                if not _sheprd_status(workspace)[0]:
                    raise _fail("isolated workspace was unmuted")
                latest_panes = _panes(client, workspace)
                if _live_terminals(latest_panes, workspace, terminals):
                    return _place_in_existing(
                        cwd,
                        client=client,
                        worker_env=worker_env,
                        lead=lead,
                        lead_status=lead_status,
                        workspace=workspace,
                        tracked_terminals=terminals,
                        pre_tab_panes=first_panes + latest_panes,
                    )
    return _place_fresh(
        cwd,
        client=client,
        worker_env=worker_env,
        lead=lead,
        lead_status=lead_status,
        pre_create_ids=pre_create_ids,
    )


def place_isolated(cwd: str, *, client: HerdrClient, worker_env: Mapping[str, str]) -> str:
    lead = _lead_identity(client)
    directory = _state_path().parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with locks.admit_lock(directory):
            return _place_locked(cwd, client=client, worker_env=worker_env, lead=lead)
    except HdError as error:
        if str(error) == locks.ADMIT_BUSY:
            raise _fail("another placement is in progress") from None
        raise
