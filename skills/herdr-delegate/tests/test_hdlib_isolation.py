from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import hdlib.env as hd_env
import hdlib.isolation as isolation
import hdlib.spawn as spawn
import hdlib.wt as wt_module
import pytest
from hdlib.errors import HdError
from hdlib.herdr import SubprocessHerdr


def completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def pane_record(pane: dict[str, Any]) -> dict[str, Any]:
    return {
        "pane_id": pane["pane_id"],
        "workspace_id": pane["workspace_id"],
        "tab_id": pane["tab_id"],
        "terminal_id": pane["terminal_id"],
        "cwd": pane["cwd"],
        "focused": pane.get("focused", False),
    }


class FakeHerdr(SubprocessHerdr):
    def __init__(self, repo: Path) -> None:
        super().__init__()
        self.repo = str(repo)
        self.workspaces: dict[str, dict[str, Any]] = {
            "w1": {"label": "~", "focused": True, "checkout_path": str(repo)}
        }
        self.panes: dict[str, dict[str, Any]] = {
            "w1:p1": {
                "pane_id": "w1:p1",
                "workspace_id": "w1",
                "tab_id": "w1:t1",
                "terminal_id": "term_lead",
                "cwd": str(repo),
                "focused": True,
            }
        }
        self.ws_seq = 1
        self.pane_seq = 1
        self.tab_seq = 1
        self.term_seq = 0
        self.run_calls: list[tuple[str, ...]] = []
        self.tab_calls: list[dict[str, Any]] = []
        self.split_calls: list[dict[str, Any]] = []
        self.closed_panes: list[str] = []
        self.create_mode = "ok"
        self.tab_mode = "ok"
        self.tab_terminal_bogus = False
        self.on_tab_create: Callable[[], None] | None = None
        self.unicode_panes = False
        self.replay_root: dict[str, Any] = {}
        self.stale_listing: tuple[str, str] | None = None
        self.pane_list_counts: dict[str, int] = {}

    def new_terminal(self) -> str:
        self.term_seq += 1
        return f"term_{self.term_seq:04d}"

    def add_pane(self, workspace: str, tab: str, cwd: str) -> dict[str, Any]:
        self.pane_seq += 1
        pane_id = f"{workspace}:p{self.pane_seq}"
        pane = {
            "pane_id": pane_id,
            "workspace_id": workspace,
            "tab_id": tab,
            "terminal_id": self.new_terminal(),
            "cwd": cwd,
            "focused": False,
        }
        self.panes[pane_id] = pane
        return pane

    def add_workspace(self, label: str) -> str:
        self.ws_seq += 1
        workspace = f"w{self.ws_seq}"
        self.workspaces[workspace] = {"label": label, "focused": False}
        return workspace

    def arm_stale_listing(self, workspace: str, exclude_pane: str) -> None:
        self.stale_listing = (workspace, exclude_pane)
        self.pane_list_counts[workspace] = 0

    def remove_pane(self, pane_id: str) -> None:
        pane = self.panes.pop(pane_id, None)
        if pane is None:
            return
        workspace = str(pane["workspace_id"])
        if not any(p["workspace_id"] == workspace for p in self.panes.values()):
            self.workspaces.pop(workspace, None)

    def run(self, *args: str, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        self.run_calls.append(args)
        if args[:2] != ("workspace", "create"):
            return completed(returncode=1, stderr="unexpected run")
        if self.create_mode == "fail":
            return completed(returncode=1, stderr="boom")
        if self.create_mode == "timeout":
            raise subprocess.TimeoutExpired(args[0], timeout or 1)
        if self.create_mode == "unicode":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        if self.create_mode == "malformed":
            return completed("not json")
        if self.create_mode == "wrong_type_personal":
            workspace = self.add_workspace("personal")
            self.tab_seq = 0
            self.pane_seq = 0
            tab = f"{workspace}:t1"
            root = self.add_pane(workspace, tab, args[args.index("--cwd") + 1])
            payload = {
                "result": {
                    "type": "workspace_info",
                    "workspace": {"workspace_id": workspace, "focused": False, "label": "personal"},
                    "root_pane": pane_record(root),
                    "tab": {"tab_id": tab, "workspace_id": workspace},
                }
            }
            return completed(json.dumps(payload))
        if self.create_mode == "existing":
            payload = {
                "result": {
                    "type": "workspace_created",
                    "workspace": {"workspace_id": "w1", "focused": False, "label": "hd workers"},
                    "root_pane": {
                        "pane_id": "w1:p1",
                        "workspace_id": "w1",
                        "terminal_id": "term_lead",
                        "focused": False,
                    },
                }
            }
            return completed(json.dumps(payload))
        label = args[args.index("--label") + 1]
        cwd = args[args.index("--cwd") + 1]
        workspace = self.add_workspace(label)
        self.tab_seq = 1
        self.pane_seq = 0
        tab = f"{workspace}:t1"
        root = self.add_pane(workspace, tab, cwd)
        if self.create_mode == "focused":
            self.workspaces[workspace]["focused"] = True
        if self.create_mode == "root_focused":
            root["focused"] = True
        if self.create_mode == "live_focused":
            root["focused"] = True
        if self.create_mode == "padded_terminal":
            root["terminal_id"] = f" {root['terminal_id']} "
        if self.create_mode == "lead_terminal":
            root["terminal_id"] = "term_lead"
        if self.create_mode in ("blank_ws", "padded_ws"):
            renamed = "   " if self.create_mode == "blank_ws" else " w2 "
            self.workspaces[renamed] = self.workspaces.pop(workspace)
            old_pane = str(root["pane_id"])
            root["workspace_id"] = renamed
            root["pane_id"] = f"{renamed}:p1"
            self.panes[str(root["pane_id"])] = self.panes.pop(old_pane)
            workspace = renamed
        if self.create_mode == "lead_pane":
            old_pane = str(root["pane_id"])
            root["pane_id"] = "w1:p1"
            self.panes["w1:p1"] = root
            del self.panes[old_pane]
        reported = dict(root)
        if self.create_mode == "live_focused":
            reported["focused"] = False
        tab_record: dict[str, Any] = {"tab_id": tab, "workspace_id": workspace}
        if self.create_mode == "tab_focused":
            tab_record["focused"] = True
        payload = {
            "result": {
                "type": "workspace_created",
                "workspace": {
                    "workspace_id": workspace,
                    "focused": self.workspaces[workspace]["focused"],
                    "label": label,
                },
                "root_pane": pane_record(reported),
                "tab": tab_record,
            }
        }
        return completed(json.dumps(payload))

    def workspace_list(self, *, timeout: float | None = None) -> subprocess.CompletedProcess[str]:
        entries = [
            {
                "workspace_id": workspace,
                "label": info["label"],
                "focused": info["focused"],
                **(
                    {"worktree": {"checkout_path": info["checkout_path"]}}
                    if "checkout_path" in info
                    else {}
                ),
            }
            for workspace, info in self.workspaces.items()
        ]
        return completed(json.dumps({"result": {"workspaces": entries}}))

    def pane_list(
        self, workspace: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        if self.unicode_panes:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        if workspace not in self.workspaces:
            return completed(returncode=1, stderr="workspace not found")
        count = self.pane_list_counts.get(workspace, 0) + 1
        self.pane_list_counts[workspace] = count
        panes = [
            pane_record(pane) for pane in self.panes.values() if pane["workspace_id"] == workspace
        ]
        if self.stale_listing is not None and count == 2:
            stale_workspace, excluded = self.stale_listing
            if stale_workspace == workspace:
                panes = [pane for pane in panes if pane["pane_id"] != excluded]
        return completed(json.dumps({"result": {"panes": panes}}))

    def pane_get(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        info = self.panes.get(pane)
        if info is None:
            return completed(returncode=1, stderr="pane not found")
        return completed(json.dumps({"result": {"pane": pane_record(info)}}))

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
        self.tab_calls.append(
            {
                "workspace": workspace,
                "cwd": cwd,
                "label": label,
                "env": dict(env or {}),
                "no_focus": no_focus,
            }
        )
        if self.tab_mode == "fail":
            return completed(returncode=1, stderr="boom")
        if self.tab_mode == "timeout":
            raise subprocess.TimeoutExpired("tab", timeout or 1)
        if self.tab_mode == "malformed":
            return completed("not json")
        if self.tab_mode == "unicode":
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        if self.tab_mode in ("replay", "replay_wrong_type"):
            root = self.replay_root
            payload = {
                "result": {
                    "type": "tab_created" if self.tab_mode == "replay" else "tab_info",
                    "root_pane": pane_record(root),
                    "tab": {
                        "tab_id": root["tab_id"],
                        "workspace_id": root["workspace_id"],
                        "focused": False,
                    },
                }
            }
            return completed(json.dumps(payload))
        if workspace not in self.workspaces:
            return completed(returncode=1, stderr="workspace not found")
        self.tab_seq += 1
        tab = f"{workspace}:t{self.tab_seq}"
        root = self.add_pane(workspace, tab, cwd)
        if self.on_tab_create is not None:
            self.on_tab_create()
        if self.tab_mode == "lead_terminal":
            root["terminal_id"] = "term_lead"
        if self.tab_mode == "live_focused":
            root["focused"] = True
        reported = dict(root)
        if self.tab_terminal_bogus:
            reported["terminal_id"] = "term_bogus"
        if self.tab_mode == "root_focused":
            reported["focused"] = True
        if self.tab_mode == "live_focused":
            reported["focused"] = False
        reported_root = pane_record(reported)
        if self.tab_mode == "root_focus_missing":
            reported_root.pop("focused", None)
        payload = {
            "result": {
                "type": "tab_created",
                "root_pane": reported_root,
                "tab": {"tab_id": tab, "workspace_id": workspace},
            }
        }
        return completed(json.dumps(payload))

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
        self.split_calls.append(
            {"anchor": anchor, "cwd": cwd, "env": dict(env or {}), "no_focus": no_focus}
        )
        info = self.panes.get(anchor)
        if info is None:
            return completed(returncode=1, stderr="pane not found")
        pane = self.add_pane(str(info["workspace_id"]), str(info["tab_id"]), cwd)
        return completed(json.dumps({"result": {"pane": pane_record(pane)}}))

    def pane_close(
        self, pane: str, *, timeout: float | None = None
    ) -> subprocess.CompletedProcess[str]:
        self.closed_panes.append(pane)
        if pane not in self.panes:
            return completed(returncode=1, stderr="pane not found")
        self.remove_pane(pane)
        return completed(json.dumps({"result": {"type": "ok"}}))


class FakeSheprd:
    def __init__(self, client: FakeHerdr) -> None:
        self.client = client
        self.muted: dict[str, bool] = {}
        self.calls: list[tuple[tuple[str, ...], str]] = []
        self.mute_calls: list[str] = []
        self.stays_unmuted: set[str] = set()
        self.fail_mute: set[str] = set()
        self.status_mode = "ok"
        self.lead_backend = "herdr"
        self.mute_mode = "ok"
        self.status_hooks: list[Callable[[str], None]] = []

    def status_payload(self, workspace: str) -> str:
        backend = self.lead_backend if workspace == "w1" else "herdr"
        return json.dumps(
            {
                "backend": backend,
                "host": "Local",
                "workspace": self.client.workspaces[workspace]["label"],
                "muted": self.muted.get(workspace, False),
                "host_muted": False,
            }
        )

    def __call__(self, argv: Any, workspace_id: str) -> subprocess.CompletedProcess[str]:
        argv = tuple(argv)
        self.calls.append((argv, workspace_id))
        if argv[:2] == ("worktree", "status"):
            if self.status_mode == "timeout":
                raise subprocess.TimeoutExpired("sheprd", 1)
            if self.status_mode == "unicode":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
            if self.status_mode == "malformed":
                return completed("junk")
            for hook in self.status_hooks:
                hook(workspace_id)
            if workspace_id not in self.client.workspaces:
                return completed(
                    json.dumps(
                        {"error": {"code": "not_found", "message": "No Sheprd window shows it"}}
                    ),
                    returncode=5,
                )
            return completed(self.status_payload(workspace_id))
        if argv[:2] == ("worktree", "mute"):
            self.mute_calls.append(workspace_id)
            if workspace_id not in self.client.workspaces:
                return completed(returncode=5, stderr="not found")
            if self.mute_mode == "error_payload":
                self.muted[workspace_id] = True
                return completed(json.dumps({"error": "ambiguous"}))
            if workspace_id in self.fail_mute:
                return completed(returncode=1, stderr="refused")
            if workspace_id not in self.stays_unmuted:
                self.muted[workspace_id] = True
            return completed(self.status_payload(workspace_id))
        raise AssertionError(f"unexpected sheprd argv {argv}")


@dataclass
class Setup:
    repo: Path
    client: FakeHerdr
    sheprd: FakeSheprd
    run_dir: Path = field(default_factory=Path)


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Setup:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    cache = tmp_path / "cache"
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("HERDR_ENV", "1")
    monkeypatch.setenv("HERDR_PANE_ID", "w1:p1")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w1")
    monkeypatch.delenv("HD_ISOLATE_WORKERS", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.chdir(repo)
    client = FakeHerdr(repo)
    sheprd = FakeSheprd(client)
    monkeypatch.setattr(isolation, "_run_sheprd", sheprd)
    return Setup(repo=repo, client=client, sheprd=sheprd, run_dir=hd_env.run_dir())


def place(setup: Setup, cwd: Path | None = None) -> str:
    return spawn.place_pane(str(cwd or setup.repo), client=setup.client)


def saved_state(setup: Setup) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(
        (setup.run_dir / "isolation" / "state.json").read_text(encoding="utf-8")
    )
    return value


def test_fresh_worker_mutes_only_new_workspace_with_duplicate_label(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.add_workspace("hd workers")
    pane = place(setup)
    assert pane == "w3:p1"
    assert setup.client.workspaces[pane.split(":")[0]]["label"] == "hd workers"
    assert setup.sheprd.mute_calls == ["w3"]
    assert setup.sheprd.muted["w3"] is True
    assert setup.sheprd.muted.get("w2", False) is False
    assert setup.sheprd.muted.get("w1", False) is False
    create = setup.client.run_calls[0]
    assert create[:7] == (
        "workspace",
        "create",
        "--label",
        "hd workers",
        "--cwd",
        str(setup.repo),
        "--no-focus",
    )
    state = saved_state(setup)
    assert set(state) == {"workspace_id", "terminal_ids"}
    assert state["workspace_id"] == "w3"
    assert state["terminal_ids"] == ["term_0001"]
    assert state["terminal_ids"][0] != pane


def test_create_preserves_cwd_and_worker_and_worktree_env(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    monkeypatch.setattr(
        wt_module,
        "worktree_env",
        lambda cwd: {"HD_WORKTREE_PATH": "/wt/x", "HD_WORKTREE_NAME": "feat"},
    )
    pane = place(setup)
    assert pane == "w2:p1"
    assert setup.client.run_calls[0][5] == str(setup.repo)
    env_args = setup.client.run_calls[0][7:]
    assert env_args == (
        "--env",
        "HD_WORKER=1",
        "--env",
        "HD_WORKTREE_NAME=feat",
        "--env",
        "HD_WORKTREE_PATH=/wt/x",
    )


def test_second_worker_reuses_muted_workspace_without_remuting(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "1"
    try:
        first = place(setup)
        second = place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert first == "w2:p1"
    assert second.startswith("w2:")
    assert setup.sheprd.mute_calls == ["w2"]
    assert len(setup.client.run_calls) == 1
    assert setup.client.tab_calls[-1]["workspace"] == "w2"
    assert setup.client.tab_calls[-1]["cwd"] == str(setup.repo)
    assert setup.client.tab_calls[-1]["env"] == {"HD_WORKER": "1"}
    assert setup.client.tab_calls[-1]["no_focus"] is True
    assert saved_state(setup)["terminal_ids"] == ["term_0001", "term_0002"]


@pytest.mark.parametrize("value", [None, "0"])
def test_flag_absent_or_zero_keeps_legacy_placement(setup: Setup, value: str | None) -> None:
    if value is not None:
        os.environ["HD_ISOLATE_WORKERS"] = value
    try:
        pane = place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert pane.startswith("w1:")
    assert setup.sheprd.calls == []
    assert setup.client.run_calls == []
    assert setup.client.tab_calls[-1]["workspace"] == "w1"
    assert setup.client.tab_calls[-1]["env"] == {"HD_WORKER": "1"}
    assert setup.client.tab_calls[-1]["no_focus"] is True


def test_invalid_flag_rejects_before_any_placement(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "yes"
    try:
        with pytest.raises(HdError):
            place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert setup.sheprd.calls == []
    assert setup.client.run_calls == []
    assert setup.client.tab_calls == []
    assert setup.client.split_calls == []


@pytest.mark.parametrize("mode", ["missing", "empty"])
def test_missing_or_empty_lead_workspace_aborts_without_mute(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    if mode == "missing":
        monkeypatch.delenv("HERDR_WORKSPACE_ID", raising=False)
    else:
        monkeypatch.setenv("HERDR_WORKSPACE_ID", "  ")
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.run_calls == []


def test_lead_pane_workspace_mismatch_aborts_without_mute(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.panes["w1:p1"]["workspace_id"] = "w9"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.run_calls == []


def test_lead_status_not_herdr_aborts_without_mute(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.sheprd.lead_backend = "tmux"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.run_calls == []


def test_create_failure_and_timeout_never_mute(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = "fail"
    with pytest.raises(HdError):
        place(setup, setup.repo)
    setup.client.create_mode = "timeout"
    with pytest.raises(HdError):
        place(setup, setup.repo)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == []


def test_create_returning_existing_workspace_is_rejected_without_mute_or_close(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = "existing"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == []
    assert "w1:p1" in setup.client.panes


def test_status_timeout_aborts_without_create(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.sheprd.status_mode = "timeout"
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.run_calls == []
    assert setup.sheprd.mute_calls == []


def test_false_post_mute_status_closes_only_verified_new_pane(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.sheprd.stays_unmuted.add("w2")
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == ["w2"]
    assert setup.client.closed_panes == ["w2:p1"]
    assert "w2" not in setup.client.workspaces
    assert "w1:p1" in setup.client.panes
    assert not (setup.run_dir / "isolation" / "state.json").exists()


def test_focused_create_is_rejected_and_verified_pane_closed(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = "focused"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == ["w2:p1"]


def test_reuse_after_first_worker_gone_prunes_terminal(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "1"
    try:
        first = place(setup)
        place(setup)
        setup.client.remove_pane(first)
        third = place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert third.startswith("w2:")
    assert saved_state(setup)["terminal_ids"] == ["term_0002", "term_0003"]
    assert setup.sheprd.mute_calls == ["w2"]


def test_recycled_workspace_id_is_never_muted_or_reused(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "1"
    try:
        place(setup)
        setup.client.remove_pane("w2:p1")
        assert "w2" not in setup.client.workspaces
        setup.client.workspaces["w2"] = {"label": "hd workers", "focused": False}
        setup.sheprd.muted["w2"] = False
        setup.client.panes["w2:p9"] = {
            "pane_id": "w2:p9",
            "workspace_id": "w2",
            "tab_id": "w2:t9",
            "terminal_id": "term_other",
            "cwd": str(setup.repo),
            "focused": False,
        }
        pane = place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert pane == "w3:p1"
    assert setup.sheprd.mute_calls == ["w2", "w3"]
    assert setup.sheprd.muted.get("w2", False) is False
    assert setup.sheprd.muted["w3"] is True
    assert "w2:p9" in setup.client.panes
    assert saved_state(setup) == {"workspace_id": "w3", "terminal_ids": ["term_0002"]}


def test_disappeared_workspace_creates_a_fresh_one(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    setup.client.remove_pane("w2:p1")
    assert "w2" not in setup.client.workspaces
    pane = place(setup)
    assert pane == "w3:p1"
    assert setup.sheprd.mute_calls == ["w2", "w3"]
    assert saved_state(setup) == {"workspace_id": "w3", "terminal_ids": ["term_0002"]}
    leftovers = [p.name for p in (setup.run_dir / "isolation").iterdir()]
    assert not any(name.startswith(".state.json.tmp") for name in leftovers)


def test_saved_state_naming_the_lead_workspace_aborts(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    state_file = setup.run_dir / "isolation" / "state.json"
    state_file.write_text(
        json.dumps({"workspace_id": "w1", "terminal_ids": ["term_0001"]}), encoding="utf-8"
    )
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == ["w2"]
    assert len(setup.client.run_calls) == 1


def test_manually_unmuted_tracked_workspace_aborts_without_remute(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "1"
    try:
        place(setup)
        setup.sheprd.muted["w2"] = False
        with pytest.raises(HdError):
            place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert setup.sheprd.mute_calls == ["w2"]
    assert len(setup.client.tab_calls) == 0
    assert len(setup.client.run_calls) == 1


def test_untrusted_tab_terminal_is_never_closed(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "1"
    try:
        place(setup)
        setup.client.tab_terminal_bogus = True
        with pytest.raises(HdError):
            place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert setup.client.closed_panes == []


def test_reuse_failing_post_tab_mute_check_closes_only_new_pane(setup: Setup) -> None:
    os.environ["HD_ISOLATE_WORKERS"] = "1"
    try:
        first = place(setup)
        setup.client.on_tab_create = lambda: setup.sheprd.muted.__setitem__("w2", False)
        with pytest.raises(HdError):
            place(setup)
    finally:
        os.environ.pop("HD_ISOLATE_WORKERS", None)
    assert setup.client.closed_panes == ["w2:p2"]
    assert first in setup.client.panes
    assert setup.sheprd.mute_calls == ["w2"]


def test_sheprd_child_env_is_explicit_and_clears_terminal_routing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured["argv"] = argv
        captured.update(kwargs)
        return completed("{}")

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setenv("HC_TERMINAL_ID", "term_wrong")
    monkeypatch.setenv("HERDR_WORKSPACE_ID", "w_orig")
    before = dict(os.environ)
    isolation._run_sheprd(["worktree", "status", "--json"], "w9")
    assert captured["argv"] == ["sheprd", "worktree", "status", "--json"]
    assert captured["env"]["HERDR_WORKSPACE_ID"] == "w9"
    assert captured["env"].get("HC_TERMINAL_ID", "") == ""
    assert captured.get("shell", False) is False
    assert captured["timeout"] is not None
    assert dict(os.environ) == before


@pytest.mark.parametrize("mode", ["replay", "replay_wrong_type"])
def test_tab_replay_of_existing_pane_is_rejected_without_close_or_launch(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    unrelated = setup.client.add_pane("w2", "w2:t99", str(setup.repo))
    setup.client.replay_root = unrelated
    setup.client.tab_mode = mode
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.closed_panes == []
    assert str(unrelated["pane_id"]) in setup.client.panes
    assert saved_state(setup) == {"workspace_id": "w2", "terminal_ids": ["term_0001"]}
    assert setup.sheprd.mute_calls == ["w2"]


def test_wrong_type_fresh_reply_never_closes_personal_pane(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = "wrong_type_personal"
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.closed_panes == []
    assert "w2:p1" in setup.client.panes
    assert setup.sheprd.mute_calls == []
    assert not (setup.run_dir / "isolation" / "state.json").exists()


def test_fresh_swap_during_pre_mute_status_never_mutes(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")

    def swap(workspace: str) -> None:
        if workspace == "w2":
            setup.client.panes["w2:p1"]["terminal_id"] = "term_swap"
            setup.client.workspaces["w2"]["label"] = "other"

    setup.sheprd.status_hooks.append(swap)
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == []
    assert not (setup.run_dir / "isolation" / "state.json").exists()


def test_fresh_swap_after_final_status_is_not_handed_off(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    swapped = [False]

    def swap(workspace: str) -> None:
        if workspace == "w1" and setup.sheprd.muted.get("w2") and not swapped[0]:
            swapped[0] = True
            setup.client.panes["w2:p1"]["terminal_id"] = "term_swap"

    setup.sheprd.status_hooks.append(swap)
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == ["w2"]
    assert setup.client.closed_panes == []
    assert not (setup.run_dir / "isolation" / "state.json").exists()


def test_tab_ownership_lost_after_status_creates_fresh_workspace(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    swapped = [False]

    def swap(workspace: str) -> None:
        if workspace == "w2" and not swapped[0]:
            swapped[0] = True
            setup.client.panes["w2:p1"]["terminal_id"] = "term_other"

    setup.sheprd.status_hooks.append(swap)
    pane = place(setup)
    assert pane == "w3:p1"
    assert setup.client.tab_calls == []
    assert setup.sheprd.mute_calls == ["w2", "w3"]
    assert saved_state(setup) == {"workspace_id": "w3", "terminal_ids": ["term_0002"]}


def test_tab_final_ownership_loss_aborts_and_closes_only_new_pane(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    removed = [False]

    def hook(workspace: str) -> None:
        if workspace == "w1" and setup.client.tab_calls and not removed[0]:
            removed[0] = True
            setup.client.remove_pane("w2:p1")

    setup.sheprd.status_hooks.append(hook)
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.closed_panes == ["w2:p2"]
    assert "w2:p2" not in setup.client.panes
    assert saved_state(setup) == {"workspace_id": "w2", "terminal_ids": ["term_0001"]}


@pytest.mark.parametrize(
    "mode", ["blank_ws", "padded_ws", "padded_terminal", "lead_terminal", "lead_pane"]
)
def test_fresh_identity_attacks_rejected_without_mute_or_close(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = mode
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == []
    assert not (setup.run_dir / "isolation" / "state.json").exists()


def test_tab_claiming_lead_terminal_is_rejected_without_close(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    setup.client.tab_mode = "lead_terminal"
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.closed_panes == []
    assert saved_state(setup) == {"workspace_id": "w2", "terminal_ids": ["term_0001"]}
    assert setup.sheprd.mute_calls == ["w2"]


def test_bad_mute_acknowledgment_aborts_despite_true_post_status(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.sheprd.mute_mode = "error_payload"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == ["w2"]
    assert setup.client.closed_panes == ["w2:p1"]
    assert not (setup.run_dir / "isolation" / "state.json").exists()


@pytest.mark.parametrize("mode", ["root_focused", "live_focused"])
def test_fresh_focus_conflicts_abort_without_mute(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = mode
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == ["w2:p1"]
    assert not (setup.run_dir / "isolation" / "state.json").exists()


@pytest.mark.parametrize("mode", ["root_focused", "live_focused", "root_focus_missing"])
def test_tab_focus_conflicts_abort_without_launch(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    setup.client.tab_mode = mode
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.closed_panes == ["w2:p2"]
    assert "w2:p1" in setup.client.panes
    assert saved_state(setup) == {"workspace_id": "w2", "terminal_ids": ["term_0001"]}


def test_undecodable_sheprd_output_is_sanitized_hd_error(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.sheprd.status_mode = "unicode"
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.run_calls == []
    assert setup.sheprd.mute_calls == []


@pytest.mark.parametrize("source", ["pane_list", "create"])
def test_undecodable_herdr_output_is_sanitized_hd_error(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    if source == "pane_list":
        setup.client.unicode_panes = True
    else:
        setup.client.create_mode = "unicode"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []


def test_undecodable_saved_state_is_sanitized_hd_error(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    state_dir = setup.run_dir / "isolation"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "state.json").write_bytes(b"\xff\xfe{}")
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.run_calls == []


def test_stale_second_pane_list_cannot_replay_existing_tab(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    place(setup)
    unrelated = setup.client.add_pane("w2", "w2:t99", str(setup.repo))
    setup.client.replay_root = unrelated
    setup.client.tab_mode = "replay"
    setup.client.arm_stale_listing("w2", str(unrelated["pane_id"]))
    with pytest.raises(HdError):
        place(setup)
    assert setup.client.closed_panes == []
    assert str(unrelated["pane_id"]) in setup.client.panes
    assert saved_state(setup) == {"workspace_id": "w2", "terminal_ids": ["term_0001"]}
    assert setup.sheprd.mute_calls == ["w2"]


def test_fresh_tab_focus_flag_conflict_aborts_with_verified_cleanup(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_ISOLATE_WORKERS", "1")
    setup.client.create_mode = "tab_focused"
    with pytest.raises(HdError):
        place(setup)
    assert setup.sheprd.mute_calls == []
    assert setup.client.closed_panes == ["w2:p1"]
    assert not (setup.run_dir / "isolation" / "state.json").exists()
