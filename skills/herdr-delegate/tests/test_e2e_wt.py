from __future__ import annotations

import contextlib
import fcntl
import json
import os
import shutil
import time
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import HdEnv


def test_create_default_worktree(hd_env: HdEnv) -> None:
    result = hd_env.hd("wt", "create", "feat-a")
    expected = hd_env.home / ".herdr" / "worktrees" / hd_env.repo.name / "feat-a"
    assert result.returncode == 0, result.output
    assert result.output == str(expected.resolve()) + "\n"
    entry = json.loads((hd_env.repo / ".git" / "hd-wt" / "feat-a.json").read_text())
    assert entry["slot"] == 1 and entry["status"] == "ready"
    assert (Path(entry["git_dir"]) / "hd-wt-id").read_text().strip() == entry["id"]


def test_spawn_named_worktree_after_move(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    old = Path(created.output.strip())
    moved = hd_env.root / "moved"
    assert hd_env.git("worktree", "move", str(old), str(moved)).returncode == 0
    spawned = hd_env.hd("spawn", "w1", "worker", "--wt", "feat-a")
    assert spawned.returncode == 0, spawned.output
    assert f"cwd={moved}" in spawned.output
    recorded = json.loads((hd_env.agent_dir("w1") / "env.json").read_text(encoding="utf-8"))
    assert recorded["HD_WORKTREE_PATH"] == str(moved)
    assert recorded["HD_WORKTREE_BRANCH"] == "feat-a"
    assert hd_env.hd("spawn", "w2", "worker", "--wt", "feat-a", "--cwd", "/tmp").returncode == 1
    assert hd_env.hd("spawn", "w3", "worker", "--wt", "missing").returncode == 1
    failed = hd_env.hd("wt", "create", "failed-wt")
    assert failed.returncode == 0, failed.output
    metadata = hd_env.repo / ".git/hd-wt/failed-wt.json"
    entry = json.loads(metadata.read_text())
    entry["status"] = "setup_failed"
    metadata.write_text(json.dumps(entry))
    assert hd_env.hd("spawn", "w4", "worker", "--wt", "failed-wt").returncode == 1


@pytest.mark.parametrize("mode", ["--wt", "--cwd"])
def test_spawn_reused_previous_worktree_path(hd_env: HdEnv, mode: str) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    old = Path(created.output.strip())
    moved = hd_env.root / "moved"
    assert hd_env.git("worktree", "move", str(old), str(moved)).returncode == 0
    listed = hd_env.hd("wt", "ls")
    assert listed.returncode == 0, listed.output
    assert str(old) in registry(hd_env, "feat-a")["previous_paths"]
    created = hd_env.hd("wt", "create", "feat-b", "--path", str(old))
    assert created.returncode == 0, created.output
    assert registry(hd_env, "feat-b")["slot"] == 2
    spawned = hd_env.hd("spawn", "w1", "worker", mode, "feat-b" if mode == "--wt" else str(old))
    assert spawned.returncode == 0, spawned.output
    recorded = json.loads((hd_env.agent_dir("w1") / "env.json").read_text(encoding="utf-8"))
    assert recorded["HD_MAIN_ROOT"] == str(hd_env.repo.resolve())
    assert recorded["HD_WORKTREE_PATH"] == str(old)
    assert recorded["HD_WORKTREE_NAME"] == "feat-b"
    assert recorded["HD_WORKTREE_BRANCH"] == "feat-b"
    assert recorded["HD_WORKTREE_SLOT"] == "2"


def test_cwd_unmarked_current_path_refuses_spawn(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    root = Path(created.output.strip())
    assert hd_env.git("worktree", "remove", str(root)).returncode == 0
    assert hd_env.git("worktree", "add", "-b", "replacement", str(root)).returncode == 0
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(root))
    assert result.returncode == 1 and "identity" in result.output
    assert root.is_dir()


def test_worktree_named_admission_identity_and_busy(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    root = Path(created.output.strip())
    lock = hd_env.repo / ".git/hd-wt/feat-a.flock"
    with lock.open("r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = hd_env.hd("spawn", "w1", "worker", "--wt", "feat-a")
        assert result.returncode == 1 and "busy" in result.output
    entry_path = hd_env.repo / ".git/hd-wt/feat-a.json"
    entry = json.loads(entry_path.read_text())
    entry["status"] = "setup_failed"
    entry_path.write_text(json.dumps(entry))
    result = hd_env.hd("spawn", "w1", "worker", "--wt", "feat-a")
    assert result.returncode == 1
    entry["status"] = "ready"
    entry_path.write_text(json.dumps(entry))
    assert hd_env.git("worktree", "remove", str(root)).returncode == 0
    assert hd_env.git("worktree", "add", "-b", "replacement", str(root)).returncode == 0
    result = hd_env.hd("spawn", "w1", "worker", "--wt", "feat-a")
    assert result.returncode == 1 and "identity" in result.output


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


def test_nested_repo_spawn_placement_blocks_remove(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    root = Path(created.output.strip())
    assert hd_env.git("init", "nested", cwd=root).returncode == 0
    entered, gate = hd_env.root / "entered", hd_env.root / "gate"
    shim = hd_env.root / "pi-shim"
    shim.mkdir()
    fake_pi = Path(__file__).resolve().parent / "pyfake" / "pi"
    (shim / "pi").write_text(
        f'#!/bin/sh\ncase "$*" in *--list-models*) touch "{entered}"; '
        f'while [ ! -e "{gate}" ]; do sleep 0.02; done;; esac\nexec "{fake_pi}" "$@"\n'
    )
    (shim / "pi").chmod(0o755)
    process = hd_env.popen(
        "spawn",
        "w1",
        "worker",
        "--cwd",
        str(root / "nested"),
        env={"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]},
    )
    try:
        wait_for_file(entered)
        refused = hd_env.hd("wt", "rm", "feat-a", "--force")
        assert refused.returncode == 1 and "busy" in refused.output
    finally:
        gate.touch()
    result = hd_env.collected(process)
    assert result.returncode == 0, result.output
    recorded = json.loads((hd_env.agent_dir("w1") / "env.json").read_text(encoding="utf-8"))
    assert recorded["HD_MAIN_ROOT"] == str(hd_env.repo.resolve())
    assert recorded["HD_WORKTREE_PATH"] == str(root)
    assert recorded["HD_WORKTREE_NAME"] == "feat-a"
    assert recorded["HD_WORKTREE_BRANCH"] == "feat-a"
    assert recorded["HD_WORKTREE_SLOT"] == "1"


def test_named_nested_worktree_locks_outer(hd_env: HdEnv) -> None:
    outer = hd_env.hd("wt", "create", "outer")
    assert outer.returncode == 0, outer.output
    root = Path(outer.output.strip())
    inner = hd_env.hd("wt", "create", "inner", "--path", str(root / "inner"))
    assert inner.returncode == 0, inner.output
    lock_path = hd_env.repo / ".git/hd-wt/outer.flock"
    with lock_path.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        refused = hd_env.hd("spawn", "w1", "worker", "--wt", "inner")
        assert refused.returncode == 1 and "busy" in refused.output
    spawned = hd_env.hd("spawn", "w1", "worker", "--wt", "inner")
    assert spawned.returncode == 0, spawned.output


def test_unmarked_provisional_manual_recovery(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    path = Path(created.output.strip())
    metadata = hd_env.repo / ".git/hd-wt/feat-a.json"
    entry = json.loads(metadata.read_text())
    Path(entry["git_dir"], "hd-wt-id").unlink()
    entry.update(status="creating", git_dir=None)
    metadata.write_text(json.dumps(entry))
    original = metadata.read_bytes()
    for args in (("wt", "setup", "feat-a"), ("wt", "rm", "feat-a", "--force")):
        result = hd_env.hd(*args)
        assert result.returncode == 1
        assert str(path) in result.output and "git worktree remove" in result.output
        assert "hd wt rm feat-a --force" in result.output
        assert path.is_dir() and metadata.read_bytes() == original
    assert hd_env.git("worktree", "remove", str(path)).returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a", "--force").returncode == 0
    next_create = hd_env.hd("wt", "create", "feat-b")
    assert next_create.returncode == 0, next_create.output
    assert registry(hd_env, "feat-b")["slot"] == 1


def test_spawn_placement_blocks_remove(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    entered, gate = hd_env.root / "entered", hd_env.root / "gate"
    shim = hd_env.root / "pi-shim"
    shim.mkdir()
    fake_pi = Path(__file__).resolve().parent / "pyfake" / "pi"
    (shim / "pi").write_text(
        f'#!/bin/sh\ncase "$*" in *--list-models*) touch "{entered}"; '
        f'while [ ! -e "{gate}" ]; do sleep 0.02; done;; esac\nexec "{fake_pi}" "$@"\n'
    )
    (shim / "pi").chmod(0o755)
    process = hd_env.popen(
        "spawn",
        "w1",
        "worker",
        "--cwd",
        a.output.strip(),
        env={"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]},
    )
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
        "on-rpc-prompt",
        ""
        "if attempt <= 2:\n    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n    turn(session, 'STATUS: done')\n",
    )
    entered, gate = hd_env.root / "entered", hd_env.root / "gate"
    shim = hd_env.root / "pi-shim"
    shim.mkdir()
    fake_pi = Path(__file__).resolve().parent / "pyfake" / "pi"
    counter = hd_env.root / "pi-calls.count"
    (shim / "pi").write_text(
        "#!/bin/sh\n"
        f'case "$*" in *--list-models*) echo x >> "{counter}"; '
        f'n=$(wc -l < "{counter}"); if [ "$n" -ge 1 ]; then touch "{entered}"; '
        f'while [ ! -e "{gate}" ]; do sleep 0.02; done; fi;; esac\n'
        f'exec "{fake_pi}" "$@"\n'
    )
    (shim / "pi").chmod(0o755)
    process = hd_env.popen(
        "ask", "w1", "Do the work.", env={"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]}
    )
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
    # Corrupt the holder socket path: probe can no longer verify the worker
    # and reports "unknown", which must fail closed even under --force.
    meta_path = hd_env.run_dir / "w1.meta.json"
    original_meta = meta_path.read_bytes()
    meta = json.loads(original_meta)
    meta["sock_path"] = "/tmp/bogus-hd.sock"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    refused = hd_env.hd("wt", "rm", "feat-a", "--force", env=lead_b)
    assert refused.returncode == 1 and "unknown" in refused.output
    meta_path.write_bytes(original_meta)
    assert hd_env.hd("stop", "w1").returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0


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


def _fail_list_models_shim(hd_env: HdEnv) -> Path:
    shim = hd_env.root / "fail-pi-bin"
    shim.mkdir(exist_ok=True)
    fake_pi = Path(__file__).resolve().parent / "pyfake" / "pi"
    (shim / "pi").write_text(
        f'#!/bin/sh\ncase "$*" in *--list-models*) exit 1;; esac\nexec "{fake_pi}" "$@"\n'
    )
    (shim / "pi").chmod(0o755)
    return shim


def test_failed_start_and_resume_keep_state(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    assert a.returncode == 0, a.output
    shim = _fail_list_models_shim(hd_env)
    failed = hd_env.hd(
        "spawn",
        "w1",
        "worker",
        "--cwd",
        a.output.strip(),
        env={"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]},
    )
    assert failed.returncode == 1
    assert not hd_env.has_state("w1.role")
    assert hd_env.hd("spawn", "w1", "worker", "--cwd", a.output.strip()).returncode == 0
    assert hd_env.hd("stop", "w1").returncode == 0
    role = hd_env.run_entry("role").read_bytes()
    session = hd_env.run_entry("session").read_bytes()
    resumed = hd_env.hd("resume", "w1", env={"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]})
    assert resumed.returncode == 1
    assert hd_env.run_entry("role").read_bytes() == role
    assert hd_env.run_entry("session").read_bytes() == session
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0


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


def test_replacing_failed_start_does_not_block_original_worktree(hd_env: HdEnv) -> None:
    a = hd_env.hd("wt", "create", "feat-a")
    b = hd_env.hd("wt", "create", "feat-b")
    assert a.returncode == b.returncode == 0
    shim = _fail_list_models_shim(hd_env)
    failed = hd_env.hd(
        "spawn",
        "w1",
        "worker",
        "--cwd",
        a.output.strip(),
        env={"PATH": str(shim) + os.pathsep + hd_env.env["PATH"]},
    )
    assert failed.returncode == 1
    started = hd_env.hd("spawn", "w1", "worker", "--cwd", b.output.strip())
    assert started.returncode == 0, started.output
    assert hd_env.hd("stop", "w1").returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0
    assert hd_env.hd("wt", "rm", "feat-b").returncode == 0


def test_failed_git_add_cleans_provisional_entry(hd_env: HdEnv) -> None:
    current = hd_env.git("branch", "--show-current").stdout.strip()
    result = hd_env.hd("wt", "create", "feat-a", "--branch", current)
    assert result.returncode == 1
    assert not (hd_env.repo / ".git" / "hd-wt" / "feat-a.json").exists()
    assert hd_env.git("branch", "--show-current").stdout.strip() == current
    created = hd_env.hd("wt", "create", "feat-b")
    assert created.returncode == 0, created.output
    assert registry(hd_env, "feat-b")["slot"] == 1


def test_setup_hook_env_and_clean_stdout(hd_env: HdEnv) -> None:
    import subprocess

    hook = hd_env.repo / ".llstack" / "wt-setup"
    hook.parent.mkdir()
    hook.write_text(
        '#!/bin/sh\nprintf \'%s\\n\' "$HD_MAIN_ROOT" "$HD_WORKTREE_PATH" '
        '"$HD_WORKTREE_NAME" "$HD_WORKTREE_BRANCH" "$HD_WORKTREE_SLOT" '
        '"$SENTINEL" > marker\necho noisy\n'
    )
    hook.chmod(0o755)
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
        ).returncode
        == 0
    )
    result = subprocess.run(
        [str(hd_env.hd_path), "wt", "create", "feat-a"],
        cwd=hd_env.repo,
        env=hd_env.child_env({"SENTINEL": "present"}),
        capture_output=True,
        text=True,
    )
    path = hd_env.home / ".herdr" / "worktrees" / hd_env.repo.name / "feat-a"
    assert result.returncode == 0, result.stderr
    assert result.stdout == str(path.resolve()) + "\n"
    assert "noisy" in result.stderr
    assert (path / "marker").read_text().splitlines() == [
        str(hd_env.repo.resolve()),
        str(path.resolve()),
        "feat-a",
        "feat-a",
        "1",
        "present",
    ]


def commit_hook(hd_env: HdEnv, name: str, body: str, executable: bool = True) -> None:
    hook = hd_env.repo / ".llstack" / name
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\n" + body + "\n")
    hook.chmod(0o755 if executable else 0o644)
    assert hd_env.git("add", ".llstack").returncode == 0
    result = hd_env.git(
        "-c", "user.name=test", "-c", "user.email=test@example.com", "commit", "-qm", "hook"
    )
    assert result.returncode == 0, result.stderr


def test_setup_failure_recovery_and_branch(hd_env: HdEnv) -> None:
    commit_hook(hd_env, "wt-setup", "exit 1")
    failed = hd_env.hd("wt", "create", "feat-a")
    assert (
        failed.returncode == 1
        and "hd wt setup feat-a" in failed.output
        and "hd wt rm feat-a --force" in failed.output
    )
    entry = registry(hd_env, "feat-a")
    path = Path(entry["path"])
    assert path.is_dir() and entry["status"] == "setup_failed" and entry["slot"] == 1
    assert hd_env.hd("wt", "create", "feat-b", "--no-setup").returncode == 0
    assert registry(hd_env, "feat-b")["slot"] == 2
    hook = path / ".llstack" / "wt-setup"
    hook.write_text("#!/bin/sh\necho $HD_WORKTREE_SLOT:$HD_WORKTREE_BRANCH > marker\n")
    assert hd_env.git("switch", "-c", "other", cwd=path).returncode == 0
    setup = hd_env.hd("wt", "setup", "feat-a")
    assert setup.returncode == 0, setup.output
    assert (path / "marker").read_text().strip() == "1:other"
    assert registry(hd_env, "feat-a")["status"] == "ready"
    assert hd_env.hd("wt", "setup", "missing").returncode == 1


def test_nonexecutable_setup_and_no_setup(hd_env: HdEnv) -> None:
    commit_hook(hd_env, "wt-setup", "exit 0", executable=False)
    result = hd_env.hd("wt", "create", "feat-a")
    assert result.returncode == 1 and "chmod +x" in result.output
    assert registry(hd_env, "feat-a")["status"] == "setup_failed"
    result = hd_env.hd("wt", "create", "feat-b", "--no-setup")
    assert result.returncode == 0 and registry(hd_env, "feat-b")["status"] == "ready"


def test_branch_local_hook(hd_env: HdEnv) -> None:
    commit_hook(hd_env, "wt-setup", "echo main-v1 > marker")
    assert hd_env.git("switch", "-c", "feat-branch").returncode == 0
    hook = hd_env.repo / ".llstack" / "wt-setup"
    hook.write_text("#!/bin/sh\necho branch-v2 > marker\n")
    assert hd_env.git("add", ".llstack").returncode == 0
    assert (
        hd_env.git(
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "branch hook",
        ).returncode
        == 0
    )
    assert hd_env.git("switch", "-").returncode == 0
    result = hd_env.hd("wt", "create", "wt-b", "--branch", "feat-branch")
    assert result.returncode == 0, result.output
    assert (Path(result.output.strip()) / "marker").read_text().strip() == "branch-v2"


def test_teardown_failure_force_and_slot_reuse(hd_env: HdEnv) -> None:
    commit_hook(hd_env, "wt-teardown", "exit 1")
    created = hd_env.hd("wt", "create", "feat-a")
    path = Path(created.output.strip())
    failed = hd_env.hd("wt", "rm", "feat-a")
    assert failed.returncode == 1 and path.is_dir()
    assert registry(hd_env, "feat-a")["status"] == "ready"
    assert registry(hd_env, "feat-a")["slot"] == 1
    assert hd_env.git("show-ref", "--verify", "refs/heads/feat-a").returncode == 0
    forced = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert (
        forced.returncode == 0
        and "WARNING" in forced.output
        and "external resources" in forced.output
    )
    assert not path.exists()
    assert hd_env.hd("wt", "create", "feat-b").returncode == 0
    assert registry(hd_env, "feat-b")["slot"] == 1


def test_teardown_locked_retry_once(hd_env: HdEnv) -> None:
    counter = hd_env.root / "counter"
    commit_hook(hd_env, "wt-teardown", f"echo ran >> '{counter}'")
    created = hd_env.hd("wt", "create", "feat-a")
    path = Path(created.output.strip())
    assert hd_env.git("worktree", "lock", str(path)).returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a", "--force").returncode == 1
    assert registry(hd_env, "feat-a")["teardown_done"] is True
    assert hd_env.git("worktree", "unlock", str(path)).returncode == 0
    assert hd_env.hd("wt", "rm", "feat-a", "--force").returncode == 0
    assert counter.read_text().splitlines() == ["ran"]


def test_teardown_environment(hd_env: HdEnv) -> None:
    marker = hd_env.root / "teardown-env"
    commit_hook(
        hd_env,
        "wt-teardown",
        "test -d \"$HD_WORKTREE_PATH\" || exit 1\nprintf '%s\\n' "
        '"$HD_MAIN_ROOT" "$HD_WORKTREE_PATH" "$HD_WORKTREE_NAME" '
        f'"$HD_WORKTREE_BRANCH" "$HD_WORKTREE_SLOT" > \'{marker}\'',
    )
    created = hd_env.hd("wt", "create", "feat-a")
    path = Path(created.output.strip())
    assert hd_env.hd("wt", "rm", "feat-a").returncode == 0
    assert marker.read_text().splitlines() == [
        str(hd_env.repo.resolve()),
        str(path),
        "feat-a",
        "feat-a",
        "1",
    ]
    assert not path.exists()


def test_killed_supervisor_orphan_recovery(hd_env: HdEnv) -> None:
    import signal
    import subprocess

    started = hd_env.root / "hook-started"
    commit_hook(hd_env, "wt-setup", f"sleep 300 &\necho started > '{started}'\nwait")
    supervisor = subprocess.Popen(
        [str(hd_env.hd_path), "wt", "create", "feat-a"],
        cwd=hd_env.repo,
        env=hd_env.child_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    metadata = hd_env.repo / ".git" / "hd-wt" / "feat-a.json"
    try:
        deadline = time.monotonic() + 10
        entry: dict[str, Any] = {}
        while time.monotonic() < deadline:
            if metadata.exists():
                entry = json.loads(metadata.read_text())
                if entry.get("hook_identity") and started.exists():
                    break
            time.sleep(0.02)
        assert entry.get("hook_identity") and started.exists()
        pgid = entry["hook_pgid"]
        supervisor.kill()
        supervisor.wait(timeout=5)
        refused = hd_env.hd("wt", "rm", "feat-a")
        assert refused.returncode == 1
        removed = hd_env.hd("wt", "rm", "feat-a", "--force")
        assert removed.returncode == 0, removed.output
        assert not Path(entry["path"]).exists()
        from hdlib.wt import _group_alive

        assert not _group_alive(pgid)
        entry = {}
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait()
        if entry.get("hook_pgid"):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(entry["hook_pgid"], signal.SIGKILL)


def test_setup_recovers_killed_create(hd_env: HdEnv) -> None:
    import signal
    import subprocess

    started = hd_env.root / "hook-started"
    commit_hook(hd_env, "wt-setup", f"sleep 300 &\necho started > '{started}'\nwait")
    supervisor = subprocess.Popen(
        [str(hd_env.hd_path), "wt", "create", "feat-a"],
        cwd=hd_env.repo,
        env=hd_env.child_env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    metadata = hd_env.repo / ".git" / "hd-wt" / "feat-a.json"
    entry: dict[str, Any] = {}
    try:
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if metadata.exists():
                entry = json.loads(metadata.read_text())
                if entry.get("hook_identity") and started.exists():
                    break
            time.sleep(0.02)
        assert entry.get("hook_identity") and started.exists()
        supervisor.kill()
        supervisor.wait(timeout=5)
        hook = Path(entry["path"]) / ".llstack" / "wt-setup"
        hook.write_text("#!/bin/sh\necho $HD_WORKTREE_SLOT > marker\n")
        result = hd_env.hd("wt", "setup", "feat-a")
        assert result.returncode == 0, result.output
        assert (Path(entry["path"]) / "marker").read_text().strip() == "1"
        assert registry(hd_env, "feat-a")["status"] == "ready"
        from hdlib.wt import _group_alive

        assert not _group_alive(entry["hook_pgid"])
        entry = {}
    finally:
        if supervisor.poll() is None:
            supervisor.kill()
            supervisor.wait()
        if entry.get("hook_pgid"):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(entry["hook_pgid"], signal.SIGKILL)


def test_executable_no_setup_skips_hook(hd_env: HdEnv) -> None:
    commit_hook(hd_env, "wt-setup", "touch marker")
    result = hd_env.hd("wt", "create", "feat-a", "--no-setup")
    assert result.returncode == 0
    assert not (Path(result.output.strip()) / "marker").exists()
    assert registry(hd_env, "feat-a")["status"] == "ready"


def test_nonexecutable_teardown(hd_env: HdEnv) -> None:
    commit_hook(hd_env, "wt-teardown", "exit 0", executable=False)
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0
    result = hd_env.hd("wt", "rm", "feat-a")
    assert result.returncode == 1 and "chmod +x" in result.output
    assert registry(hd_env, "feat-a")["status"] == "ready"
    result = hd_env.hd("wt", "rm", "feat-a", "--force")
    assert result.returncode == 0 and "WARNING" in result.output


def test_recovery_refuses_unattributed_process(hd_env: HdEnv) -> None:
    import subprocess

    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0
    process = subprocess.Popen(["sleep", "300"], start_new_session=True)
    metadata = hd_env.repo / ".git" / "hd-wt" / "feat-a.json"
    try:
        entry = json.loads(metadata.read_text())
        entry["status"] = "creating"
        entry["hook_pgid"] = process.pid
        entry["hook_identity"] = ["not-the-boot", "not-the-start"]
        metadata.write_text(json.dumps(entry))
        result = hd_env.hd("wt", "rm", "feat-a", "--force")
        assert result.returncode == 1 and "cannot safely identify" in result.output
        assert process.poll() is None
        assert Path(entry["path"]).is_dir()
    finally:
        process.kill()
        process.wait()


def test_setup_state_recovery_and_removing_refusal(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0
    metadata = hd_env.repo / ".git" / "hd-wt" / "feat-a.json"
    entry = json.loads(metadata.read_text())
    entry["status"] = "creating"
    metadata.write_text(json.dumps(entry))
    assert hd_env.hd("wt", "setup", "feat-a").returncode == 0
    assert registry(hd_env, "feat-a")["status"] == "ready"
    entry = registry(hd_env, "feat-a")
    entry["status"] = "removing"
    metadata.write_text(json.dumps(entry))
    assert hd_env.hd("wt", "setup", "feat-a").returncode == 1
    assert registry(hd_env, "feat-a")["status"] == "removing"


def test_teardown_uses_current_branch(hd_env: HdEnv) -> None:
    marker = hd_env.root / "branch"
    commit_hook(hd_env, "wt-teardown", f'echo "$HD_WORKTREE_BRANCH" > "{marker}"')
    created = hd_env.hd("wt", "create", "feat-a")
    path = Path(created.output.strip())
    assert hd_env.git("switch", "-c", "other", cwd=path).returncode == 0
    result = hd_env.hd("wt", "rm", "feat-a")
    assert result.returncode == 0, result.output
    assert marker.read_text().strip() == "other"


def test_wt_commands_reject_invalid_session_without_mutating(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a", env={"HD_SESSION": "a..b"})
    assert created.returncode == 1
    assert "invalid HD_SESSION" in created.output
    assert not (hd_env.repo / ".git" / "hd-wt" / "feat-a.json").exists()
    removed = hd_env.hd("wt", "rm", "feat-a", env={"HD_SESSION": "../bad"})
    assert removed.returncode == 1
    assert "invalid HD_SESSION" in removed.output


def test_wt_commands_require_a_session_selector(hd_env: HdEnv) -> None:
    env = {"HD_SESSION": None, "HC_TERMINAL_ID": None, "HERDR_PANE_ID": None}
    created = hd_env.hd("wt", "create", "feat-a", env=env)
    assert created.returncode == 1
    assert "HD_SESSION=<id>" in created.output
    assert not (hd_env.repo / ".git" / "hd-wt" / "feat-a.json").exists()
    listed = hd_env.hd("wt", "ls", env=env)
    assert listed.returncode == 1
    assert "HD_SESSION=<id>" in listed.output
