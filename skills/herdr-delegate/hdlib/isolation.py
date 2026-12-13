from __future__ import annotations

import contextlib
import json
import os
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from . import env as environment
from . import locks
from .errors import HdError
from .herdr import HerdrClient

COMMAND_TIMEOUT_S = 10.0
SHEPRD_TIMEOUT_S = 5.0


def _fail(message: str) -> HdError:
    return HdError(f"isolated placement: {message}")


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
    except (OSError, subprocess.SubprocessError):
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


def _sheprd_status(workspace_id: str) -> tuple[bool, bool]:
    payload = _sheprd_payload(["worktree", "status", "--json"], workspace_id)
    if payload.get("backend") != "herdr":
        raise _fail("sheprd status is not herdr")
    muted = payload.get("muted")
    host_muted = payload.get("host_muted")
    if not isinstance(muted, bool) or not isinstance(host_muted, bool):
        raise _fail("sheprd status is ambiguous")
    return (muted, host_muted)


def _sheprd_mute(workspace_id: str) -> None:
    _sheprd_payload(["worktree", "mute", "--json"], workspace_id)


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
    except (OSError, subprocess.SubprocessError):
        raise _fail("pane list failed") from None
    panes = _result_payload(completed, "pane list failed").get("panes")
    if not isinstance(panes, list) or not all(isinstance(pane, dict) for pane in panes):
        raise _fail("pane list failed")
    return panes


def _workspace_ids(client: HerdrClient) -> list[str]:
    try:
        completed = client.workspace_list(timeout=COMMAND_TIMEOUT_S)
    except (OSError, subprocess.SubprocessError):
        raise _fail("workspace list failed") from None
    entries = _result_payload(completed, "workspace list failed").get("workspaces")
    if not isinstance(entries, list):
        raise _fail("workspace list failed")
    identifiers: list[str] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise _fail("workspace list failed")
        identifier = entry.get("workspace_id")
        if not isinstance(identifier, str) or not identifier:
            raise _fail("workspace list failed")
        identifiers.append(identifier)
    if len(set(identifiers)) != len(identifiers):
        raise _fail("workspace list is ambiguous")
    return identifiers


def _live_owned_pane(
    panes: list[dict[str, Any]], workspace: str, pane_id: str, terminal_id: str
) -> bool:
    matches = [pane for pane in panes if pane.get("pane_id") == pane_id]
    return (
        len(matches) == 1
        and matches[0].get("workspace_id") == workspace
        and matches[0].get("terminal_id") == terminal_id
    )


def _live_terminals(panes: list[dict[str, Any]], workspace: str, tracked: list[str]) -> list[str]:
    live: list[str] = []
    for terminal_id in tracked:
        matches = [
            pane
            for pane in panes
            if pane.get("terminal_id") == terminal_id
            and pane.get("workspace_id") == workspace
            and isinstance(pane.get("pane_id"), str)
            and bool(pane.get("pane_id"))
        ]
        if len(matches) == 1:
            live.append(terminal_id)
    return live


def _close_verified(client: HerdrClient, workspace: str, pane_id: str, terminal_id: str) -> None:
    try:
        panes = _panes(client, workspace)
        if not _live_owned_pane(panes, workspace, pane_id, terminal_id):
            return
        client.pane_close(pane_id, timeout=COMMAND_TIMEOUT_S)
    except Exception:
        return


def _state_path() -> Path:
    return environment.run_dir() / "isolation" / "state.json"


def _load_state(lead_workspace: str) -> tuple[str, list[str]] | None:
    path = _state_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError:
        raise _fail("saved isolation state is unreadable") from None
    try:
        payload = json.loads(text)
    except ValueError:
        raise _fail("saved isolation state is malformed") from None
    if not isinstance(payload, dict) or set(payload) != {"workspace_id", "terminal_ids"}:
        raise _fail("saved isolation state is malformed")
    workspace = payload.get("workspace_id")
    terminals = payload.get("terminal_ids")
    if not isinstance(workspace, str) or not workspace:
        raise _fail("saved isolation state is malformed")
    if not isinstance(terminals, list) or not all(
        isinstance(term, str) and term for term in terminals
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


def _lead_workspace(client: HerdrClient) -> str:
    source = environment.environment()
    workspace = source.get("HERDR_WORKSPACE_ID", "").strip()
    pane = source.get("HERDR_PANE_ID", "").strip()
    if not workspace or not pane:
        raise _fail("lead workspace or pane is not set")
    matches = [entry for entry in _panes(client, workspace) if entry.get("pane_id") == pane]
    if len(matches) != 1 or matches[0].get("workspace_id") != workspace:
        raise _fail("lead pane does not match the lead workspace")
    return workspace


def _nonempty(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _place_in_existing(
    cwd: str,
    *,
    client: HerdrClient,
    worker_env: Mapping[str, str],
    lead_workspace: str,
    lead_status: tuple[bool, bool],
    workspace: str,
    live_terminals: list[str],
) -> str:
    candidate: tuple[str, str, str] | None = None
    try:
        try:
            completed = client.tab_create(
                workspace,
                cwd=cwd,
                label=f"agents {Path.cwd().name}",
                env=worker_env,
                no_focus=True,
                timeout=COMMAND_TIMEOUT_S,
            )
        except (OSError, subprocess.SubprocessError):
            raise _fail("tab create failed") from None
        result = _result_payload(completed, "tab create failed")
        root = result.get("root_pane")
        if not isinstance(root, dict):
            raise _fail("tab create failed")
        pane_id = _nonempty(root.get("pane_id"))
        terminal_id = _nonempty(root.get("terminal_id"))
        if pane_id and terminal_id and root.get("workspace_id") == workspace:
            candidate = (workspace, pane_id, terminal_id)
        if result.get("type") != "tab_created" or candidate is None or root.get("focused") is True:
            raise _fail("tab create failed")
        pane_id = candidate[1]
        terminal_id = candidate[2]
        if not _live_owned_pane(_panes(client, workspace), workspace, pane_id, terminal_id):
            raise _fail("tab create failed")
        if not _sheprd_status(workspace)[0]:
            raise _fail("isolated workspace is not muted")
        if _sheprd_status(lead_workspace) != lead_status:
            raise _fail("lead mute state changed")
        terminals = list(live_terminals)
        if terminal_id not in terminals:
            terminals.append(terminal_id)
        _save_state(workspace, terminals)
        return pane_id
    except HdError:
        if candidate is not None:
            _close_verified(client, candidate[0], candidate[1], candidate[2])
        raise


def _place_fresh(
    cwd: str,
    *,
    client: HerdrClient,
    worker_env: Mapping[str, str],
    lead_workspace: str,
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
    candidate: tuple[str, str, str] | None = None
    try:
        try:
            completed = client.run(*arguments, timeout=COMMAND_TIMEOUT_S)
        except (OSError, subprocess.SubprocessError):
            raise _fail("workspace create failed") from None
        result = _result_payload(completed, "workspace create failed")
        workspace = result.get("workspace")
        root = result.get("root_pane")
        if not isinstance(workspace, dict) or not isinstance(root, dict):
            raise _fail("workspace create failed")
        workspace_id = _nonempty(workspace.get("workspace_id"))
        pane_id = _nonempty(root.get("pane_id"))
        terminal_id = _nonempty(root.get("terminal_id"))
        if (
            workspace_id
            and pane_id
            and terminal_id
            and root.get("workspace_id") == workspace_id
            and workspace_id != lead_workspace
            and workspace_id not in pre_create_ids
        ):
            candidate = (workspace_id, pane_id, terminal_id)
        if (
            result.get("type") != "workspace_created"
            or candidate is None
            or workspace.get("focused") is not False
        ):
            raise _fail("workspace create failed")
        workspace_id = candidate[0]
        pane_id = candidate[1]
        terminal_id = candidate[2]
        if not _live_owned_pane(_panes(client, workspace_id), workspace_id, pane_id, terminal_id):
            raise _fail("workspace create failed")
        _sheprd_status(workspace_id)
        _sheprd_mute(workspace_id)
        if not _sheprd_status(workspace_id)[0]:
            raise _fail("isolated workspace is not muted")
        if _sheprd_status(lead_workspace) != lead_status:
            raise _fail("lead mute state changed")
        _save_state(workspace_id, [terminal_id])
        return pane_id
    except HdError:
        if candidate is not None:
            _close_verified(client, candidate[0], candidate[1], candidate[2])
        raise


def _place_locked(
    cwd: str,
    *,
    client: HerdrClient,
    worker_env: Mapping[str, str],
    lead_workspace: str,
) -> str:
    lead_status = _sheprd_status(lead_workspace)
    pre_create_ids = _workspace_ids(client)
    saved = _load_state(lead_workspace)
    if saved is not None:
        workspace, terminals = saved
        if terminals and workspace in pre_create_ids:
            live = _live_terminals(_panes(client, workspace), workspace, terminals)
            if live:
                if not _sheprd_status(workspace)[0]:
                    raise _fail("isolated workspace was unmuted")
                return _place_in_existing(
                    cwd,
                    client=client,
                    worker_env=worker_env,
                    lead_workspace=lead_workspace,
                    lead_status=lead_status,
                    workspace=workspace,
                    live_terminals=live,
                )
    return _place_fresh(
        cwd,
        client=client,
        worker_env=worker_env,
        lead_workspace=lead_workspace,
        lead_status=lead_status,
        pre_create_ids=pre_create_ids,
    )


def place_isolated(cwd: str, *, client: HerdrClient, worker_env: Mapping[str, str]) -> str:
    lead_workspace = _lead_workspace(client)
    directory = _state_path().parent
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with locks.admit_lock(directory):
            return _place_locked(
                cwd, client=client, worker_env=worker_env, lead_workspace=lead_workspace
            )
    except HdError as error:
        if str(error) == locks.ADMIT_BUSY:
            raise _fail("another placement is in progress") from None
        raise
