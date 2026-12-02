from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import HdEnv


def test_fake_named_agent_tracks_closed_pane(hd_env: HdEnv) -> None:
    started = hd_env.herdr("agent", "start", "worker", "--pane", "p42", "--kind", "pi")
    assert started.returncode == 0, started.stderr
    result = hd_env.herdr("agent", "get", "worker")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result"]["agent"]["pane_id"] == "p42"
    closed = hd_env.herdr("pane", "close", "p42")
    assert closed.returncode == 0, closed.stderr
    result = hd_env.herdr("agent", "get", "worker")
    assert result.returncode == 1
    assert json.loads(result.stderr)["error"]["code"] == "agent_not_found"


def test_create_default_worktree(hd_env: HdEnv) -> None:
    result = hd_env.hd("wt", "create", "feat-a")
    expected = hd_env.home / ".herdr" / "worktrees" / hd_env.repo.name / "feat-a"
    assert result.returncode == 0, result.output
    assert result.output == str(expected.resolve()) + "\n"
    entry = json.loads((hd_env.repo / ".git" / "hd-wt" / "feat-a.json").read_text())
    assert entry["slot"] == 1 and entry["status"] == "ready"
    assert (Path(entry["git_dir"]) / "hd-wt-id").read_text().strip() == entry["id"]


def test_live_agent_blocks_removal_until_stopped(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    spawned = hd_env.hd("spawn", "w1", "worker", "--cwd", created.output.strip())
    assert spawned.returncode == 0, spawned.output
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "w1" in refused.output
    stopped = hd_env.hd("stop", "w1")
    assert stopped.returncode == 0, stopped.output
    removed = hd_env.hd("wt", "rm", "feat-a")
    assert removed.returncode == 0, removed.output


def registry(hd_env: HdEnv, name: str) -> dict[str, Any]:
    return cast(
        dict[str, Any], json.loads((hd_env.repo / ".git" / "hd-wt" / f"{name}.json").read_text())
    )


def test_main_head_default_and_slot_reuse(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    root = Path(a.output.strip())
    (root / "new").write_text("new")
    assert hd_env.git("add", "new", cwd=root).returncode == 0
    commit = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "new",
        cwd=root,
    )
    assert commit.returncode == 0, commit.stderr
    b = hd_env.hd("wt", "create", "feat-b", cwd=root)
    assert b.returncode == 0, b.output
    b2 = hd_env.hd("wt", "create", "feat-b2", "--base", "HEAD", cwd=root)
    assert b2.returncode == 0, b2.output
    assert not (Path(b.output.strip()) / "new").exists()
    assert (Path(b2.output.strip()) / "new").exists()
    assert registry(hd_env, "feat-b")["slot"] == 2
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0
    c = hd_env.hd("wt", "create", "feat-c")
    assert c.returncode == 0, c.output
    assert registry(hd_env, "feat-c")["slot"] == 1


def test_moved_and_replaced_checkout_identity(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    old = Path(a.output.strip())
    new = hd_env.root / "moved"
    assert hd_env.git("worktree", "move", str(old), str(new)).returncode == 0
    b = hd_env.hd("wt", "create", "feat-b")
    assert b.returncode == 0, b.output
    assert registry(hd_env, "feat-b")["slot"] == 2
    listed = hd_env.hd("wt", "ls")
    assert (
        listed.returncode == 0 and "feat-a\t1\tready" in listed.output and str(new) in listed.output
    )
    assert hd_env.git("worktree", "remove", str(new)).returncode == 0
    assert hd_env.git("worktree", "add", "-b", "replacement", str(new)).returncode == 0
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "identity" in refused.output
    assert new.is_dir()


def test_dirty_and_locked_recovery(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    path = Path(a.output.strip())
    (path / "dirty").write_text("dirty")
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 1
    assert hd_env.git("worktree", "lock", str(path)).returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a", "--force").returncode == 1
    assert registry(hd_env, "feat-a")["status"] == "removing"
    assert hd_env.git("worktree", "unlock", str(path)).returncode == 0
    removed = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert removed.returncode == 0, removed.output
    assert not path.exists()


def test_branch_preflight_and_existing_branch(hd_env: HdEnv) -> None:
    assert hd_env.git("branch", "existing").returncode == 0
    e = hd_env.hd("wt", "create", "feat-e", "--branch", "existing")
    assert e.returncode == 0, e.output
    assert registry(hd_env, "feat-e")["created_branch"] is None
    assert hd_env.hd("wt", "rm", "feat-e", "--force", "--delete-branch").returncode == 1
    assert (
        hd_env.hd("wt", "create", "feat-f", "--branch", "existing", "--base", "HEAD").returncode
        == 1
    )
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    path = Path(a.output.strip())
    (path / "new").write_text("new")
    assert hd_env.git("add", "new", cwd=path).returncode == 0
    assert (
        hd_env.git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "new",
            cwd=path,
        ).returncode
        == 0
    )
    assert hd_env.hd("wt", "rm", "feat-a", "--delete-branch").returncode == 1
    assert path.is_dir() and registry(hd_env, "feat-a")["status"] == "ready"
    assert hd_env.git("branch", "upstream", "HEAD").returncode == 0
    assert hd_env.git("config", "branch.feat-a.remote", ".").returncode == 0
    assert hd_env.git("config", "branch.feat-a.merge", "refs/heads/upstream").returncode == 0
    assert hd_env.git("merge", "--ff-only", "feat-a").returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a", "--delete-branch").returncode == 0
    assert hd_env.git("show-ref", "--verify", "refs/heads/feat-a").returncode != 0


def test_delete_branch_refuses_unmerged_branch_shadowed_by_tag(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    path = Path(created.output.strip())
    (path / "new").write_text("new")
    assert hd_env.git("add", "new", cwd=path).returncode == 0
    committed = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "unmerged",
        cwd=path,
    )
    assert committed.returncode == 0, committed.stderr
    assert hd_env.git("tag", "feat-a", "HEAD").returncode == 0
    branch = hd_env.git("rev-parse", "refs/heads/feat-a").stdout.strip()
    tag = hd_env.git("rev-parse", "refs/tags/feat-a").stdout.strip()
    assert hd_env.git("merge-base", "--is-ancestor", "feat-a", "HEAD").returncode == 0
    assert hd_env.git("merge-base", "--is-ancestor", "refs/heads/feat-a", "HEAD").returncode == 1
    entry = registry(hd_env, "feat-a")
    refused = hd_env.hd("wt", "rm", "feat-a", "--delete-branch")
    assert refused.returncode == 1, refused.output
    assert path.is_dir() and registry(hd_env, "feat-a") == entry
    branch_after = hd_env.git("rev-parse", "--verify", "refs/heads/feat-a")
    tag_after = hd_env.git("rev-parse", "--verify", "refs/tags/feat-a")
    assert branch_after.returncode == 0 and branch_after.stdout.strip() == branch
    assert tag_after.returncode == 0 and tag_after.stdout.strip() == tag


@pytest.mark.parametrize("name", ["a..b", "../escape", "a/b", "foo.lock"])
def test_invalid_names(hd_env: HdEnv, name: str) -> None:
    assert hd_env.hd("wt", "create", name).returncode == 1


def test_endpoint_mismatch_and_provisional_recovery(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip()).returncode == 0
    assert (
        hd_env.hd("wt", "rm", "feat-a", "--force", env={"HERDR_SESSION": "other"}).returncode == 1
    )
    assert hd_env.hd("stop", "w1").returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0
    entry = {
        "name": "pending",
        "id": "token",
        "slot": 1,
        "path": str(hd_env.root / "absent"),
        "git_dir": None,
        "created_branch": "pending",
        "status": "creating",
    }
    file = hd_env.repo / ".git" / "hd-wt" / "pending.json"
    file.write_text(json.dumps(entry))
    assert hd_env.hd("wt", "rm", "pending", "--force").returncode == 0
    assert not file.exists()


def test_bare_repository_with_linked_worktree(hd_env: HdEnv) -> None:
    bare = hd_env.root / "bare.git"
    assert hd_env.git("clone", "--bare", str(hd_env.repo), str(bare)).returncode == 0
    linked = hd_env.root / "linked"
    assert hd_env.git("--git-dir", str(bare), "worktree", "add", str(linked)).returncode == 0
    assert hd_env.hd("wt", "ls", cwd=linked).returncode == 1
    assert hd_env.hd("wt", "create", "feature", cwd=linked).returncode == 1


def wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + 15
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert path.exists(), str(path)


def test_create_overlap_and_concurrent_slots(hd_env: HdEnv) -> None:
    shim = hd_env.root / "bin"
    shim.mkdir()
    git = shutil.which("git")
    assert git
    gate = hd_env.root / "gate"
    entered = hd_env.root / "entered"
    (shim / "git").write_text(
        f'#!/bin/sh\ncase "$*" in *"worktree add"*feat-a*) touch "{entered}"; '
        f'while [ ! -e "{gate}" ]; do sleep 0.02; done;; esac\nexec "{git}" "$@"\n'
    )
    (shim / "git").chmod(0o755)
    environ = {"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]}
    first = hd_env.popen("wt", "create", "feat-a", env=environ)
    try:
        wait_for_file(entered)
        refused = hd_env.hd("wt", "rm", "feat-a", "--force", env=environ)
        assert refused.returncode == 1 and "busy" in refused.output
        second = hd_env.popen("wt", "create", "feat-b", env=environ)
        second_result = hd_env.collected(second)
        assert second_result.returncode == 0, second_result.output
    finally:
        gate.touch()
    first_result = hd_env.collected(first)
    assert first_result.returncode == 0, first_result.output
    assert {registry(hd_env, "feat-a")["slot"], registry(hd_env, "feat-b")["slot"]} == {1, 2}


def test_spawn_placement_blocks_remove(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    entered, gate = hd_env.root / "entered", hd_env.root / "gate"
    hd_env.write_hook(
        "on-tab-create", f'touch "{entered}"\nwhile [ ! -e "{gate}" ]; do sleep 0.02; done\n'
    )
    process = hd_env.popen("spawn", "w1", "worker", "--cwd", a.output.strip())
    try:
        wait_for_file(entered)
        refused = hd_env.hd("wt", "rm", "feat-a", "--force")
        assert refused.returncode == 1 and "busy" in refused.output
        assert Path(a.output.strip()).is_dir()
    finally:
        gate.touch()
    result = hd_env.collected(process)
    assert result.returncode == 0, result.output


def test_fallback_handoff_blocks_remove(hd_env: HdEnv) -> None:
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}]}},
        }
    )
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip()).returncode == 0
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt <= 2:\n    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n    turn(session, 'STATUS: done')\n",
    )
    entered, gate = hd_env.root / "entered", hd_env.root / "gate"
    hd_env.write_hook(
        "on-pane-close", f'touch "{entered}"\nwhile [ ! -e "{gate}" ]; do sleep 0.02; done\n'
    )
    process = hd_env.popen("ask", "w1", "Do the work.")
    try:
        wait_for_file(entered)
        refused = hd_env.hd("wt", "rm", "feat-a", "--force")
        assert refused.returncode == 1 and "busy" in refused.output
        assert Path(a.output.strip()).is_dir()
    finally:
        gate.touch()
    result = hd_env.collected(process)
    assert "fallback" in result.output, result.output


def test_cross_lead_and_transport_failure(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    path = Path(a.output.strip())
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", str(path)).returncode == 0
    lead_b = {"HERDR_PANE_ID": "w1:t1:p99"}
    listed = hd_env.hd("wt", "ls")
    assert listed.returncode == 0 and "w1" in listed.output
    refused = hd_env.hd("wt", "rm", "feat-a", "--force", env=lead_b)
    assert refused.returncode == 1 and "w1" in refused.output
    other = {**lead_b, "HERDR_SESSION": "different"}
    refused = hd_env.hd("wt", "rm", "feat-a", "--force", env=other)
    assert refused.returncode == 1 and "unknown" in refused.output
    shim = hd_env.root / "probe-bin"
    shim.mkdir()
    fake = Path(hd_env.env["PATH"].split(os.pathsep)[0]) / "herdr"
    script = shim / "herdr"
    script.write_text(
        f'#!/bin/sh\nif [ "$1 $2" = "pane get" ]; then echo bad >&2; exit 1; fi\n'
        f'exec "{fake}" "$@"\n'
    )
    script.chmod(0o755)
    broken = {**lead_b, "PATH": str(shim) + os.pathsep + hd_env.env["PATH"]}
    assert hd_env.hd("stop", "w1").returncode == 0
    before = registry(hd_env, "feat-a")
    refused = hd_env.hd("wt", "rm", "feat-a", "--force", env=broken)
    assert refused.returncode == 1 and "unknown" in refused.output
    assert registry(hd_env, "feat-a") == before and path.is_dir()
    result = hd_env.hd("wt", "rm", "feat-a", env=lead_b)
    assert result.returncode == 0, result.output


def test_branch_checked_out_elsewhere_and_switch(hd_env: HdEnv) -> None:
    assert hd_env.git("branch", "other").returncode == 0
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    path = Path(a.output.strip())
    assert hd_env.git("switch", "other", cwd=path).returncode == 0
    third = hd_env.root / "third"
    assert hd_env.git("worktree", "add", str(third), "feat-a").returncode == 0
    refused = hd_env.hd("wt", "rm", "feat-a", "--force", "--delete-branch")
    assert refused.returncode == 1 and path.is_dir()
    assert registry(hd_env, "feat-a")["status"] == "ready"
    assert hd_env.git("worktree", "remove", str(third)).returncode == 0
    removed = hd_env.hd("wt", "rm", "feat-a", "--force", "--delete-branch")
    assert removed.returncode == 0, removed.output
    assert hd_env.git("show-ref", "--verify", "refs/heads/other").returncode == 0
    assert hd_env.git("show-ref", "--verify", "refs/heads/feat-a").returncode != 0


def test_cli_usage_and_collisions(hd_env: HdEnv) -> None:
    usage = hd_env.hd()
    assert usage.returncode == 2 and "hd wt" in usage.output
    assert hd_env.hd("wt", "bogus").returncode == 2
    assert hd_env.hd("wt", "create", "name", "--bogus").returncode == 2
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    before = registry(hd_env, "feat-a")
    assert hd_env.hd("wt", "create", "feat-a").returncode == 1
    assert hd_env.hd("wt", "create", "feat-b", "--path", a.output.strip()).returncode == 1
    assert registry(hd_env, "feat-a") == before


def test_failed_start_and_resume_keep_pane_visible(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    hd_env.write_hook("on-agent-start", "exit 1\n")
    failed = hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip())
    assert failed.returncode == 1
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "w1" in refused.output
    pane = hd_env.run_entry("pane").read_text().strip()
    assert hd_env.herdr("pane", "close", pane).returncode == 0
    (hd_env.fake / "on-agent-start").unlink()
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip()).returncode == 0
    assert hd_env.hd("stop", "w1").returncode == 0
    role = hd_env.run_entry("role").read_bytes()
    session = hd_env.run_entry("session").read_bytes()
    hd_env.write_hook("on-agent-start", "exit 1\n")
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 1
    assert hd_env.run_entry("role").read_bytes() == role
    assert hd_env.run_entry("session").read_bytes() == session
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "w1" in refused.output


def test_replacement_same_path_is_not_adopted(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    path = Path(a.output.strip())
    old = registry(hd_env, "feat-a")
    assert hd_env.git("worktree", "remove", str(path)).returncode == 0
    assert hd_env.git("worktree", "add", "-b", "replacement", str(path)).returncode == 0
    actual = hd_env.git("rev-parse", "--path-format=absolute", "--git-dir", cwd=path)
    assert actual.returncode == 0 and actual.stdout.strip() == old["git_dir"]
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "identity" in refused.output
    assert path.is_dir() and registry(hd_env, "feat-a") == old


def test_ls_includes_unmanaged_checkout(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip()).returncode == 0
    other = hd_env.root / "unmanaged"
    assert hd_env.git("worktree", "add", "-b", "unmanaged", str(other)).returncode == 0
    result = hd_env.hd("wt", "ls")
    assert result.returncode == 0, result.output
    rows = [line.split("\t") for line in result.output.splitlines()]
    assert len(rows) == 3
    assert any(row[:3] == ["feat-a", "1", "ready"] and row[-1] == "w1" for row in rows)
    assert sum(row[:3] == ["-", "-", "-"] for row in rows) == 2


def test_moved_agent_cwd_and_symlink_are_protected(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    old = Path(a.output.strip())
    link = hd_env.root / "link"
    link.symlink_to(old)
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(link / "src"))
    assert result.returncode == 0, result.output
    assert Path(hd_env.run_entry("cwd").read_text().strip()) == old / "src"
    moved = hd_env.root / "moved"
    assert hd_env.git("worktree", "move", str(old), str(moved)).returncode == 0
    assert hd_env.hd("wt", "ls").returncode == 0
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "w1" in refused.output and moved.exists()
    assert hd_env.hd("stop", "w1").returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0


def test_replacing_failed_start_keeps_original_pane_visible(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    b = hd_env.hd("wt", "create", "feat-b")
    assert a.returncode == b.returncode == 0
    hd_env.write_hook("on-agent-start", "exit 1\n")
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip()).returncode == 1
    (hd_env.fake / "on-agent-start").unlink()
    started = hd_env.hd("spawn", "w1", "worker", "--cwd", b.output.strip())
    assert started.returncode == 0, started.output
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "w1" in refused.output


def test_failed_git_add_cleans_provisional_entry(hd_env: HdEnv) -> None:
    current = hd_env.git("branch", "--show-current").stdout.strip()
    result = hd_env.hd("wt", "create", "feat-a", "--branch", current)
    assert result.returncode == 1
    assert not (hd_env.repo / ".git" / "hd-wt" / "feat-a.json").exists()
    assert hd_env.git("branch", "--show-current").stdout.strip() == current
    created = hd_env.hd("wt", "create", "feat-b")
    assert created.returncode == 0, created.output
    assert registry(hd_env, "feat-b")["slot"] == 1


def test_zcode_live_pane_blocks_removal(hd_env: HdEnv) -> None:
    from test_e2e_zcode import zcode_setup

    zcode_setup(hd_env)
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    spawned = hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip())
    assert spawned.returncode == 0, spawned.output
    refused = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert refused.returncode == 1 and "w1" in refused.output
    assert hd_env.hd("stop", "w1").returncode == 0
    removed = hd_env.hd("wt", "rm", "feat-a")
    assert removed.returncode == 0, removed.output
