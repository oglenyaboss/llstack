from __future__ import annotations

import errno
import json
import os
import subprocess
import sys
from pathlib import Path

import hdlib.brief as briefs
import hdlib.config as config
import hdlib.gitops as gitops
import hdlib.reply as reply
import hdlib.state as hd_state
import hdlib.verify as verify
import hdlib.wt as wt
import pytest
from conftest import HdEnv, copied_skill
from hdlib.errors import HdError

SKILL = Path(__file__).resolve().parents[1]


def write_models(hd_env: HdEnv) -> None:
    (hd_env.fake / "pi-models").write_text("prov m1\nprov strong\n", encoding="utf-8")


def ui_config(hd_env: HdEnv) -> None:
    write_models(hd_env)
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "des": {"role": "designer", "harness": "pi", "model": "prov/strong"},
                "uc": {"role": "ui-critic", "harness": "pi", "model": "prov/strong"},
            },
        }
    )


def linked_worktree(hd_env: HdEnv, name: str = "linked") -> Path:
    path = hd_env.root / name
    added = hd_env.git("worktree", "add", "-q", str(path), "-b", name)
    assert added.returncode == 0, added.stderr
    return path


def spawn_ok(hd_env: HdEnv, *args: str, executable: Path | None = None) -> str:
    result = hd_env.hd("spawn", *args, executable=executable)
    assert result.returncode == 0, result.output
    return result.output


def done_turn(hd_env: HdEnv, *, payload: bool = True, extra: str = "") -> None:
    body = ""
    if payload:
        body += "write_payload(target)\n"
    body += extra
    body += "turn(session, 'did it\\nSTATUS: done')\n"
    hd_env.hook("on-rpc-prompt", body)


def last_rejected(hd_env: HdEnv) -> dict[str, object]:
    entries = hd_env.journal_entries("rejected")
    assert entries, "no rejected journal entry"
    return entries[-1]


def last_ask(hd_env: HdEnv, name: str = "") -> dict[str, object]:
    entries = [
        entry for entry in hd_env.journal_entries("ask") if not name or entry.get("name") == name
    ]
    assert entries, f"no ask journal entry for {name}"
    return entries[-1]


def test_resolve_slot_designer_requires_explicit_slot_model(tmp_path: Path) -> None:
    cfg = {
        "default": {
            "harness": "pi",
            "model": "prov/cheap",
            "fallback": [{"model": "prov/fb"}],
        },
        "slots": {"des": {"role": "designer"}},
    }
    with pytest.raises(HdError, match="requires an explicit model"):
        config.resolve_slot(cfg, "des", env={"HOME": str(tmp_path)})
    cfg["slots"] = {"ui": {"role": "ui-critic"}}
    with pytest.raises(HdError, match="requires an explicit model"):
        config.resolve_slot(cfg, "ui", env={"HOME": str(tmp_path)})


def test_resolve_slot_strict_roles_fallback_and_cli_override(tmp_path: Path) -> None:
    cfg = {
        "default": {
            "harness": "pi",
            "model": "prov/cheap",
            "fallback": [{"model": "prov/fb"}],
        },
        "slots": {"des": {"role": "designer", "model": "prov/strong"}},
    }
    resolved = config.resolve_slot(cfg, "des", env={"HOME": str(tmp_path)})
    assert resolved.model == "prov/strong"
    assert resolved.fallback == []
    overridden = config.resolve_slot(cfg, "des", model="prov/other", env={"HOME": str(tmp_path)})
    assert overridden.model == "prov/other"
    with_fallback = {
        "default": {"harness": "pi", "model": "prov/cheap"},
        "slots": {
            "des": {
                "role": "designer",
                "model": "prov/strong",
                "fallback": [{"model": "prov/fb"}],
            }
        },
    }
    with pytest.raises(HdError, match="does not allow a fallback"):
        config.resolve_slot(with_fallback, "des", env={"HOME": str(tmp_path)})


def test_check_role_harness_pi_only_and_tuples_unchanged() -> None:
    assert config.BUILTIN_SLOTS == ("sidekick", "worker", "scout", "reviewer", "researcher")
    assert config.HARNESSES == ("pi",)
    for role in ("designer", "ui-critic"):
        config.check_role_harness("cfg.json", "slot1", role, "pi")
        for harness in ("codex", "zcode"):
            with pytest.raises(HdError, match="supports harness pi only"):
                config.check_role_harness("cfg.json", "slot1", role, harness)


def test_validate_designer_brief_cases() -> None:
    briefs.validate_designer_brief("Goal: x\nScope: `src/a.tsx`")
    briefs.validate_designer_brief("Goal: x\nScope: `src/a.tsx`\nCheck: `test -f src/a.tsx`")
    bad = [
        "Goal: x",
        "Goal: x\nScope: `**`",
        "Goal: x\nScope: `../out`",
        "Goal: x\nScope: `/abs`",
        "Goal: x\nScope: `.`",
        "Goal: x\nScope: `*`",
        "Goal: x\nScope: `src/a.tsx`\nRed: skip",
        "Goal: x\nScope: `src/a.tsx`\nScope: `src/b.tsx`",
        "Goal: x\nScope:",
        "Goal: x\nScope: `src/a.tsx`\nCheck: `true`",
    ]
    for brief in bad:
        with pytest.raises(HdError):
            briefs.validate_designer_brief(brief)
    with pytest.raises(HdError, match="Red: is not allowed for designer"):
        briefs.validate_designer_brief("Scope: `src/a.tsx`\nRed: skip")


def test_validate_readonly_ui_critic_rejects_check_scope_red() -> None:
    for brief in ("Check: `echo 1`", "Scope: `a.py`", "Red: skip", "Critique."):
        if brief == "Critique.":
            briefs.validate_readonly_brief("ui-critic", brief)
            continue
        with pytest.raises(HdError):
            briefs.validate_readonly_brief("ui-critic", brief)


def test_require_non_primary_worktree(hd_env: HdEnv) -> None:
    linked = linked_worktree(hd_env)
    assert wt.require_non_primary_worktree(linked) == Path(linked.resolve())
    assert wt.require_non_primary_worktree(linked / "src") == Path(linked.resolve())
    with pytest.raises(HdError, match="non-primary git worktree"):
        wt.require_non_primary_worktree(hd_env.repo)
    link = hd_env.root / "main-link"
    link.symlink_to(hd_env.repo, target_is_directory=True)
    with pytest.raises(HdError, match="non-primary git worktree"):
        wt.require_non_primary_worktree(link)
    plain = hd_env.root / "plain"
    plain.mkdir()
    with pytest.raises(HdError, match="non-primary git worktree"):
        wt.require_non_primary_worktree(plain)


def test_diff_changed_strict(hd_env: HdEnv) -> None:
    base = gitops.snapshot_tree(hd_env.repo)
    assert base
    assert verify.diff_changed_strict(hd_env.repo, base) == []
    with pytest.raises(HdError):
        verify.diff_changed_strict(hd_env.repo, "0" * 40)
    (hd_env.repo / "src" / "a.txt").write_text("changed\n", encoding="utf-8")
    assert verify.diff_changed_strict(hd_env.repo, base) == ["src/a.txt"]


def test_designer_and_ui_critic_spawn_harness_restrictions(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    for agent in ("zcode", "codex"):
        refused = hd_env.hd("spawn", "d1", "des", "--cwd", str(linked), "--agent", agent)
        assert refused.returncode != 0, refused.output
        assert '"pi"' in refused.output
        assert "pi-only" in refused.output
    refused = hd_env.hd("spawn", "uc", "uc", "--agent", "codex")
    assert refused.returncode != 0
    assert '"pi"' in refused.output


def test_designer_spawn_requires_non_primary_worktree(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    main = hd_env.hd("spawn", "d1", "des", "--cwd", str(hd_env.repo))
    assert main.returncode != 0
    assert "non-primary git worktree" in main.output
    link = hd_env.root / "main-link"
    link.symlink_to(hd_env.repo, target_is_directory=True)
    via_link = hd_env.hd("spawn", "d1", "des", "--cwd", str(link))
    assert via_link.returncode != 0
    assert "non-primary git worktree" in via_link.output
    plain = hd_env.root / "plain"
    plain.mkdir()
    non_git = hd_env.hd("spawn", "d1", "des", "--cwd", str(plain))
    assert non_git.returncode != 0
    assert "non-primary git worktree" in non_git.output
    linked = linked_worktree(hd_env)
    spawned = spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    assert "role=designer" in spawned
    created = hd_env.hd("wt", "create", "des-wt")
    assert created.returncode == 0, created.output
    managed = spawn_ok(hd_env, "d2", "des", "--wt", "des-wt")
    assert "role=designer" in managed


def test_designer_ask_brief_rejections_and_followup(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    bad = [
        "Goal: x",
        "Goal: x\nScope: `**`",
        "Goal: x\nScope: `../out`",
        "Goal: x\nScope: `src/a.tsx`\nRed: skip",
    ]
    for brief in bad:
        refused = hd_env.hd("ask", "d1", brief, cwd=linked)
        assert refused.returncode != 0, refused.output
        assert last_rejected(hd_env)["kind"] == "designer_brief"
    done_turn(
        hd_env,
        extra=(
            "Path('src').mkdir(exist_ok=True)\n"
            "Path('src/a.tsx').write_text('proposal\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd("ask", "d1", "Goal: x\nScope: `src/a.tsx`", cwd=linked)
    assert answered.returncode == 0, answered.output
    assert "STATUS: done" in answered.output
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert "--- check:" not in answered.output
    assert "--- red" not in answered.output
    assert not hd_env.has_state("d1.check-exit")
    followup = hd_env.hd("ask", "d1", "Continue please.", cwd=linked)
    assert followup.returncode != 0
    assert last_rejected(hd_env)["kind"] == "designer_brief"


def test_designer_ask_with_check_runs(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    done_turn(
        hd_env,
        extra=(
            "Path('src').mkdir(exist_ok=True)\n"
            "Path('src/a.tsx').write_text('proposal\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd(
        "ask",
        "d1",
        "Goal: x\nScope: `src/a.tsx`\nCheck: `test -f src/a.tsx`",
        cwd=linked,
    )
    assert answered.returncode == 0, answered.output
    assert "--- check: test -f src/a.tsx" in answered.output
    assert "exit=0" in answered.output
    assert "--- red" not in answered.output
    entry = last_ask(hd_env, "d1")
    assert entry["role"] == "designer"
    assert entry["claims"] is None


def test_designer_ask_rejects_primary_cwd_state(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    hd_env.state_file("d1.cwd").write_text(str(hd_env.repo) + "\n", encoding="utf-8")
    refused = hd_env.hd("ask", "d1", "Goal: x\nScope: `src/a.tsx`")
    assert refused.returncode != 0
    assert last_rejected(hd_env)["kind"] == "designer_worktree"


def test_designer_tree_exclusivity_blocks_worker_and_critic(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    spawn_ok(hd_env, "w1", "worker", "--cwd", str(linked))
    spawn_ok(hd_env, "uc", "uc", "--cwd", str(linked))
    spawn_ok(hd_env, "w2", "worker")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "if target == 'd1':\n"
        "    for name, brief in (\n"
        "        ('w1', 'Do the work.'),\n"
        "        ('uc', 'Critique the screen.'),\n"
        "        ('w2', 'Do the work.'),\n"
        "    ):\n"
        "        run = subprocess.run(\n"
        "            [os.environ['HD'], 'ask', name, brief],\n"
        "            capture_output=True, text=True,\n"
        "        )\n"
        "        (fake / f'{name}.excl-rc').write_text(str(run.returncode), encoding='utf-8')\n"
        "        (fake / f'{name}.excl-out').write_text(\n"
        "            run.stdout + run.stderr, encoding='utf-8')\n"
        "    write_payload(target)\n"
        "elif target == 'w2':\n"
        "    write_payload(target)\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = hd_env.hd("ask", "d1", "Goal: x\nScope: `src/a.tsx`", cwd=linked)
    assert answered.returncode == 0, answered.output
    fake = hd_env.fake
    assert (fake / "w1.excl-rc").read_text(encoding="utf-8").strip() != "0"
    assert "cannot ask worker w1: active ask in" in (fake / "w1.excl-out").read_text(
        encoding="utf-8"
    )
    assert (fake / "uc.excl-rc").read_text(encoding="utf-8").strip() != "0"
    assert "active designer in" in (fake / "uc.excl-out").read_text(encoding="utf-8")
    assert (fake / "w2.excl-rc").read_text(encoding="utf-8").strip() == "0"


def test_ui_critic_brief_rejections(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    cases = [
        ("Critique.\nCheck: `echo 1`", "readonly_check"),
        ("Critique.\nScope: `a.py`", "ui_critic_brief"),
        ("Critique.\nRed: skip", "ui_critic_brief"),
    ]
    for brief, kind in cases:
        refused = hd_env.hd("ask", "uc", brief)
        assert refused.returncode != 0, refused.output
        assert last_rejected(hd_env)["kind"] == kind


def test_ui_critic_valid_ask(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(hd_env)
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: done" in answered.output
    assert "--- scope: 0 changed, 0 outside Scope" in answered.output
    assert "--- claims" not in answered.output
    entry = last_ask(hd_env, "uc")
    assert entry["role"] == "ui-critic"
    assert entry["claims"] is None
    assert entry["status"] == "STATUS: done"


def test_ui_critic_empty_payload_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(hd_env, payload=False)
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    assert hd_env.prompt_calls() == 1
    assert last_ask(hd_env, "uc")["status"] == "STATUS: invalid"


def test_ui_critic_needs_decision_without_payload_preserves_status(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        "turn(session, 'STATUS: needs_decision\\nQUESTION: missing screenshot')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: needs_decision" in answered.output
    assert "QUESTION: missing screenshot" in answered.output
    assert "--- critic: invalid" not in answered.output
    assert "--- critic:" not in answered.output
    assert hd_env.prompt_calls() == 1
    entry = last_ask(hd_env, "uc")
    assert entry["role"] == "ui-critic"
    assert entry["claims"] is None
    assert entry["status"] == "STATUS: needs_decision"


def test_ui_critic_repo_edit_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(
        hd_env,
        extra="Path('src/evil.txt').write_text('evil\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    assert "--- scope: 1 changed, 1 outside Scope" in answered.output
    assert hd_env.prompt_calls() == 1
    assert "--- autofix" not in answered.output
    assert "src/evil.txt" in hd_env.state_file("uc.changed").read_text(encoding="utf-8")
    assert "src/evil.txt" in hd_env.state_file("uc.outside").read_text(encoding="utf-8")
    entry = last_ask(hd_env, "uc")
    assert entry["status"] == "STATUS: invalid"
    assert entry["claims"] is None


def test_ui_critic_head_moved_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(
        hd_env,
        extra=(
            "subprocess.run(['git', '-c', 'user.name=test', '-c',"
            " 'user.email=test@example.com', 'commit', '--allow-empty',"
            " '-qm', 'move'], check=True)\n"
        ),
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "--- critic: inconclusive" in answered.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: inconclusive"


def test_ui_critic_diff_failure_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(
        hd_env,
        extra="state_file('uc.base').write_text('0' * 40 + '\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "--- critic: inconclusive" in answered.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: inconclusive"


def test_designer_resume_keeps_no_stale_fallback(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    stopped = hd_env.hd("stop", "d1")
    assert stopped.returncode == 0, stopped.output
    hd_env.state_file("d1.fallback").write_text(
        '[{"harness":"pi","model":"prov/m1","thinking":""}]\n', encoding="utf-8"
    )
    resumed = hd_env.hd("resume", "d1")
    assert resumed.returncode == 0, resumed.output
    assert "role=designer" in resumed.output
    assert hd_env.state_file("d1.fallback").read_text(encoding="utf-8") == "[]\n"


def test_role_files_contract() -> None:
    designer = (SKILL / "roles" / "designer.md").read_text(encoding="utf-8")
    for fragment in (
        "# Role: designer",
        "proposal-only",
        "non-primary",
        "_envelope.md",
        "pre-code 5-line plan",
        "real data",
        "## Design floor",
        "DESIGN.md",
        "own visual judgment",
        "- Design floor:",
        "tabular-nums",
        "aspect",
        "contain",
        "Visible editing affordances",
        "shared UI kit",
        "## Design Notes",
        "STATUS: needs_decision",
        "Never commit/push",
    ):
        assert fragment in designer, f"designer.md: missing {fragment}"
    assert "Surface hierarchy + 1 accent" not in designer
    assert "Semantic `Badge`" not in designer
    assert "no files outside the worktree except the assigned OUTPUT_FILE." in designer
    critic = (SKILL / "roles" / "ui-critic.md").read_text(encoding="utf-8")
    for fragment in (
        "# Role: ui-critic",
        "fresh-context",
        "read-only",
        "only OUTPUT_FILE",
        "0–4",
        "## Findings",
        "Task attempted",
        "State / viewport + capture",
        "Expected vs observed",
        "Concrete fix",
        "## Top Fix",
        "## Unverified / Missing Evidence",
        "No task failures observed on the checked scenarios.",
        "never claim approval",
    ):
        assert fragment in critic, f"ui-critic.md: missing {fragment}"


def test_copied_skill_loads_designer_and_ui_critic(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    copy = copied_skill(hd_env.root / "elsewhere" / "skills" / "herdr-delegate")
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked), executable=copy / "hd")
    assert f"--append-system-prompt {copy / 'roles' / 'designer.md'}" in hd_env.start_args("d1")
    spawn_ok(hd_env, "uc", "uc", executable=copy / "hd")
    assert f"--append-system-prompt {copy / 'roles' / 'ui-critic.md'}" in hd_env.start_args("uc")


def test_designer_spawn_rejects_primary_pinned_session(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    main_session = hd_env.root / "main-session.jsonl"
    main_session.write_text(
        json.dumps({"type": "session", "cwd": str(hd_env.repo)}) + "\n", encoding="utf-8"
    )
    refused = hd_env.hd("spawn", "d1", "des", "--cwd", str(linked), "--session", str(main_session))
    assert refused.returncode != 0, refused.output
    assert "--session" in refused.output
    assert hd_env.pane_calls() == 0
    linked_session = hd_env.root / "linked-session.jsonl"
    linked_session.write_text(
        json.dumps({"type": "session", "cwd": str(linked)}) + "\n", encoding="utf-8"
    )
    spawned = spawn_ok(hd_env, "d1", "des", "--cwd", str(linked), "--session", str(linked_session))
    assert "role=designer" in spawned


def test_ui_critic_failed_settlement_replays_on_wait_and_result(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(hd_env, payload=False)
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    waited = hd_env.hd("wait", "uc")
    assert waited.returncode == 0, waited.output
    assert "STATUS: failed" in waited.output
    assert "STATUS: done" not in waited.output
    assert "--- critic: invalid" in waited.output
    result = hd_env.hd("result", "uc")
    assert result.returncode == 0, result.output
    assert "STATUS: failed" in result.output
    assert "STATUS: done" not in result.output
    assert "--- critic: invalid" in result.output
    done_turn(hd_env, payload=True)
    again = hd_env.hd("ask", "uc", "Critique again.")
    assert again.returncode == 0, again.output
    assert "STATUS: done" in again.output
    assert "--- critic:" not in again.output


def test_ui_critic_needs_decision_edit_rewrites_status(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "write_payload(target)\n"
        "Path('src/evil.txt').write_text('evil\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: needs_decision\\nQUESTION: q?')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert reply.status_line(answered.output) == "STATUS: failed"
    assert "STATUS: needs_decision" not in answered.output
    assert "QUESTION: q?" in answered.output
    assert "--- critic: invalid" in answered.output


def test_diff_changed_strict_subdir_relative_and_quote(hd_env: HdEnv) -> None:
    assert hd_env.git("config", "diff.relative", "true").returncode == 0
    base = gitops.snapshot_tree(hd_env.repo)
    assert base
    (hd_env.repo / "src" / "a.txt").write_text("changed\n", encoding="utf-8")
    assert verify.diff_changed_strict(hd_env.repo / "src", base) == ["src/a.txt"]
    (hd_env.repo / "src" / 'quote"file').write_text("quoted\n", encoding="utf-8")
    assert verify.diff_changed_strict(hd_env.repo / "src", base) == [
        "src/a.txt",
        'src/quote"file',
    ]


def test_designer_quote_filename_scope(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    done_turn(
        hd_env,
        extra="Path('src/quote\"file').write_text('proposal\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "d1", 'Goal: x\nScope: `src/quote"file`', cwd=linked)
    assert answered.returncode == 0, answered.output
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1


def test_ui_critic_staged_index_mutation_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    done_turn(
        hd_env,
        extra=(
            "Path('src/a.txt').write_text('staged\\n', encoding='utf-8')\n"
            "subprocess.run(['git', 'add', 'src/a.txt'], check=True)\n"
            "Path('src/a.txt').write_text('base\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: invalid"


def test_ui_critic_submodule_dirty_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    subsrc = hd_env.root / "subsrc"
    subsrc.mkdir()
    assert hd_env.git("init", "-q", cwd=subsrc).returncode == 0
    (subsrc / "sub.txt").write_text("sub\n", encoding="utf-8")
    assert hd_env.git("add", "sub.txt", cwd=subsrc).returncode == 0
    committed = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "init",
        cwd=subsrc,
    )
    assert committed.returncode == 0, committed.stderr
    added = hd_env.git(
        "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(subsrc), "kit"
    )
    assert added.returncode == 0, added.stderr
    linked_commit = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "add kit",
    )
    assert linked_commit.returncode == 0, linked_commit.stderr
    spawn_ok(hd_env, "uc", "uc")
    done_turn(
        hd_env,
        extra="Path('kit/sub.txt').write_text('dirty\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output


def test_validate_designer_brief_glob_prefixes() -> None:
    briefs.validate_designer_brief("Goal: x\nScope: `src/views/**`")
    briefs.validate_designer_brief("Goal: x\nScope: `src/a.tsx`")
    for pattern in ("?*", "***", "*/a.ts", "./*", "*", "**", "**/*"):
        with pytest.raises(HdError):
            briefs.validate_designer_brief(f"Goal: x\nScope: `{pattern}`")


def test_resolve_slot_rejects_non_string_model(tmp_path: Path) -> None:
    for bad_model in (False, 123):
        cfg = {
            "default": {"harness": "pi", "model": "prov/cheap"},
            "slots": {"des": {"role": "designer", "model": bad_model}},
        }
        with pytest.raises(HdError, match="requires an explicit model"):
            config.resolve_slot(cfg, "des", env={"HOME": str(tmp_path)})
        cfg["slots"] = {"uc": {"role": "ui-critic", "model": bad_model}}
        with pytest.raises(HdError, match="requires an explicit model"):
            config.resolve_slot(cfg, "uc", env={"HOME": str(tmp_path)})


def test_ui_critic_provider_error_journals_and_flags_edit(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path('src/evil.txt').write_text('evil\\n', encoding='utf-8')\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "overloaded" in answered.output
    assert "--- critic: invalid" in answered.output
    assert "--- scope: 1 changed, 1 outside Scope" in answered.output
    assert hd_env.prompt_calls() == 2
    entry = last_ask(hd_env, "uc")
    assert entry["role"] == "ui-critic"
    assert entry["changed"] == ["src/evil.txt"]


def test_sk_auto_spawn_designer_validates_scope(hd_env: HdEnv) -> None:
    write_models(hd_env)
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "sidekick": {
                    "role": "designer",
                    "harness": "pi",
                    "model": "prov/strong",
                    "fallback": [],
                }
            },
        }
    )
    linked = linked_worktree(hd_env)
    refused = hd_env.hd("ask", "sk", "Continue.", cwd=linked)
    assert refused.returncode != 0, refused.output
    assert last_rejected(hd_env)["kind"] == "designer_brief"


def test_designer_journal_records_changed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    done_turn(
        hd_env,
        extra=(
            "Path('src').mkdir(exist_ok=True)\n"
            "Path('src/a.tsx').write_text('proposal\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd("ask", "d1", "Goal: x\nScope: `src/a.tsx`", cwd=linked)
    assert answered.returncode == 0, answered.output
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert last_ask(hd_env, "d1")["changed"] == ["src/a.tsx"]


def test_designer_reused_name_ignores_stale_red(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    (hd_env.run_dir / "d1.red-exit").write_text("0\n", encoding="utf-8")
    (hd_env.run_dir / "d1.red-out").write_text("stale\n", encoding="utf-8")
    done_turn(
        hd_env,
        extra=(
            "Path('src').mkdir(exist_ok=True)\n"
            "Path('src/a.tsx').write_text('proposal\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd("ask", "d1", "Goal: x\nScope: `src/a.tsx`", cwd=linked)
    assert answered.returncode == 0, answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1
    assert not hd_env.has_state("d1.red-exit")
    assert last_ask(hd_env, "d1")["red_exit"] is None


def test_ui_docs_contracts() -> None:
    designer = (SKILL / "roles" / "designer.md").read_text(encoding="utf-8")
    assert "no files outside the worktree except the assigned OUTPUT_FILE." in designer
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    for kind in ("designer_worktree", "designer_brief", "ui_critic_brief"):
        assert kind in skill, f"SKILL.md: missing rejected kind {kind}"
    assert "The only worker executor is `pi`" in skill
    assert "`designer` and `ui-critic` are pi-only" in skill
    assert "the experimental UI roles" not in skill
    assert "executors/zcode.md" not in skill
    ui = (SKILL / "references" / "ui.md").read_text(encoding="utf-8")
    assert "within the calling lead's session-scoped run directory" in ui
    assert "calling lead pane's run directory" not in ui


def add_submodule_kit(hd_env: HdEnv) -> None:
    subsrc = hd_env.root / "subsrc"
    subsrc.mkdir()
    assert hd_env.git("init", "-q", cwd=subsrc).returncode == 0
    (subsrc / "sub.txt").write_text("sub\n", encoding="utf-8")
    assert hd_env.git("add", "sub.txt", cwd=subsrc).returncode == 0
    committed = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "init",
        cwd=subsrc,
    )
    assert committed.returncode == 0, committed.stderr
    added = hd_env.git(
        "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(subsrc), "kit"
    )
    assert added.returncode == 0, added.stderr
    linked_commit = hd_env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-qm",
        "add kit",
    )
    assert linked_commit.returncode == 0, linked_commit.stderr


def test_fresh_spawn_restores_interrupted_red(hd_env: HdEnv) -> None:
    spawn_ok(hd_env, "w1", "worker")
    red = hd_env.run_dir / "w1.red"
    (red / "files" / "src").mkdir(parents=True)
    (red / "files" / "src" / "a.txt").write_text("uncommitted\n", encoding="utf-8")
    (red / "list").write_text("modified\tsrc/a.txt\n", encoding="utf-8")
    assert (hd_env.repo / "src" / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert hd_env.hd("stop", "w1").returncode == 0
    spawned = spawn_ok(hd_env, "w1", "worker")
    assert "role=worker" in spawned
    assert (hd_env.repo / "src" / "a.txt").read_text(encoding="utf-8") == "uncommitted\n"
    assert not red.exists()


def test_fresh_spawn_refuses_interrupted_red_without_recorded_cwd(hd_env: HdEnv) -> None:
    spawn_ok(hd_env, "w1", "worker")
    red = hd_env.run_dir / "w1.red"
    (red / "files" / "src").mkdir(parents=True)
    (red / "files" / "src" / "a.txt").write_text("uncommitted\n", encoding="utf-8")
    (red / "list").write_text("modified\tsrc/a.txt\n", encoding="utf-8")
    hd_env.state_file("w1.cwd").write_text(
        str(hd_env.root / "missing-cwd") + "\n", encoding="utf-8"
    )
    panes_before = hd_env.pane_calls()
    assert hd_env.hd("stop", "w1").returncode == 0
    refused = hd_env.hd("spawn", "w1", "worker")
    assert refused.returncode != 0, refused.output
    assert "backup left intact" in refused.output
    assert (red / "list").is_file()
    assert (red / "files" / "src" / "a.txt").read_text(encoding="utf-8") == "uncommitted\n"
    assert (hd_env.repo / "src" / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert hd_env.pane_calls() == panes_before


def test_designer_spawn_relative_session_resolves_once_against_caller_cwd(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    lead = hd_env.root / "lead"
    lead.mkdir()
    (lead / "prior.jsonl").write_text(
        json.dumps({"type": "session", "cwd": str(linked)}) + "\n", encoding="utf-8"
    )
    (linked / "prior.jsonl").write_text(
        json.dumps({"type": "session", "cwd": str(hd_env.repo)}) + "\n", encoding="utf-8"
    )
    result = hd_env.hd(
        "spawn", "d1", "des", "--cwd", str(linked), "--session", "prior.jsonl", cwd=lead
    )
    assert result.returncode == 0, result.output
    expected = str((lead / "prior.jsonl").resolve())
    assert hd_env.state_file("d1.session").read_text(encoding="utf-8").strip() == expected
    argv = json.loads((hd_env.fake / "agents" / "prior" / "argv.json").read_text(encoding="utf-8"))
    assert argv[argv.index("--session") + 1] == expected


def test_designer_spawn_rejects_session_in_subdirectory_of_requested_cwd(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    session = hd_env.root / "sub-session.jsonl"
    session.write_text(
        json.dumps({"type": "session", "cwd": str(linked / "src")}) + "\n", encoding="utf-8"
    )
    refused = hd_env.hd("spawn", "d1", "des", "--cwd", str(linked), "--session", str(session))
    assert refused.returncode != 0, refused.output
    assert "--session" in refused.output
    assert "not the requested worktree" in refused.output
    assert hd_env.pane_calls() == 0


def test_ui_critic_staged_index_mm_mutation_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    (hd_env.repo / "src" / "a.txt").write_text("indexed\n", encoding="utf-8")
    assert hd_env.git("add", "src/a.txt").returncode == 0
    (hd_env.repo / "src" / "a.txt").write_text("worktree-start\n", encoding="utf-8")
    done_turn(
        hd_env,
        extra=(
            "Path('src/a.txt').write_text('staged-new\\n', encoding='utf-8')\n"
            "subprocess.run(['git', 'add', 'src/a.txt'], check=True)\n"
            "Path('src/a.txt').write_text('worktree-start\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    assert "--- scope: 0 changed, 0 outside Scope" in answered.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: invalid"


def test_ui_critic_dirty_submodule_further_edit_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    add_submodule_kit(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    (hd_env.repo / "kit" / "sub.txt").write_text("dirty-start\n", encoding="utf-8")
    done_turn(
        hd_env,
        extra="Path('kit/sub.txt').write_text('dirty-further\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    assert "--- scope: 0 changed, 0 outside Scope" in answered.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: invalid"


def test_ui_critic_submodule_ignore_dirty_edit_fails_closed(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    add_submodule_kit(hd_env)
    assert hd_env.git("config", "submodule.kit.ignore", "dirty").returncode == 0
    spawn_ok(hd_env, "uc", "uc")
    done_turn(
        hd_env,
        extra="Path('kit/sub.txt').write_text('dirty\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "STATUS: done" not in answered.output
    assert "--- critic: invalid" in answered.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: invalid"


def test_git_state_fingerprint_uninitialized_submodule(hd_env: HdEnv) -> None:
    add_submodule_kit(hd_env)
    first = verify.git_state_fingerprint_strict(hd_env.repo)
    assert first == verify.git_state_fingerprint_strict(hd_env.repo)
    deinit = hd_env.git("submodule", "deinit", "kit")
    assert deinit.returncode == 0, deinit.stderr
    second = verify.git_state_fingerprint_strict(hd_env.repo)
    assert second != first
    assert second == verify.git_state_fingerprint_strict(hd_env.repo)
    payload = json.loads(second)
    entries = payload["submodules"]
    assert any(entry["state"] == "uninitialized" for entry in entries)
    assert any(bytes.fromhex(entry["path"]).decode("utf-8") == "kit" for entry in entries)


def test_ui_critic_clean_provider_error_replays_as_provider_error(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        "turn(session, 'partial\\nSTATUS: done', 'error', 'overloaded')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: provider_error" in answered.output
    assert "overloaded" in answered.output
    waited = hd_env.hd("wait", "uc")
    assert waited.returncode == 0, waited.output
    assert "STATUS: provider_error" in waited.output
    assert "STATUS: done" not in waited.output
    assert "--- critic: provider_error (overloaded)" in waited.output
    result = hd_env.hd("result", "uc")
    assert result.returncode == 0, result.output
    assert "STATUS: provider_error" in result.output
    assert "STATUS: done" not in result.output
    assert "--- critic: provider_error (overloaded)" in result.output
    assert last_ask(hd_env, "uc")["status"] == "STATUS: provider_error"


def test_validate_designer_brief_extglob_first_segments() -> None:
    briefs.validate_designer_brief("Goal: x\nScope: `src/views/**`")
    briefs.validate_designer_brief("Goal: x\nScope: `@scope/pkg/**`")
    for pattern in ("!(.)", "@(a|b)", "+(a)", "?(a)", "*(a)", "\\*", "..", "."):
        with pytest.raises(HdError):
            briefs.validate_designer_brief(f"Goal: x\nScope: `{pattern}`")


def test_newline_path_preserved_in_state_and_journal(
    hd_env: HdEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(hd_env.cache))
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HD_SESSION", raising=False)
    monkeypatch.setenv("HERDR_PANE_ID", "test:p0")
    spawn_ok(hd_env, "w1", "worker")
    done_turn(
        hd_env,
        extra="Path('src/line\\nbreak').write_text('proposal\\n', encoding='utf-8')\n",
    )
    answered = hd_env.hd("ask", "w1", "Do the work.\nScope: `src/**`")
    assert answered.returncode == 0, answered.output
    assert hd_state.read_lines("w1", "changed") == ["src/line\nbreak"]
    assert hd_state.read_lines("w1", "outside") == []
    entry = last_ask(hd_env, "w1")
    assert entry["changed"] == ["src/line\nbreak"]
    assert entry["outside_scope"] == []


def test_ui_critic_provider_error_non_utf8_path_fails_closed(hd_env: HdEnv) -> None:
    probe = hd_env.root / os.fsdecode(b"caf\xe9.probe")
    try:
        probe.write_text("probe\n", encoding="utf-8")
    except OSError as error:
        if error.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip("filesystem does not accept a non-UTF-8 filename")
        raise
    probe.unlink()
    ui_config(hd_env)
    spawn_ok(hd_env, "uc", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        ""
        "Path(os.fsdecode(b'src/caf\\xe9.md')).write_text('evil\\n', encoding='utf-8')\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = hd_env.hd("ask", "uc", "Critique the screen.")
    assert answered.returncode == 0, answered.output
    assert "STATUS: failed" in answered.output
    assert "--- critic: invalid" in answered.output
    assert "src/caf\ufffd.md" in answered.output
    assert hd_env.prompt_calls() == 2
    assert hd_env.state_file("uc.changed").read_bytes() == b"src/caf\xe9.md\n"
    assert hd_env.state_file("uc.outside").read_bytes() == b"src/caf\xe9.md\n"
    entry = last_ask(hd_env, "uc")
    assert entry["status"] == "STATUS: invalid"
    assert entry["changed"] == ["src/caf\ufffd.md"]


def test_reused_designer_name_critic_provider_error_has_no_stale_check(hd_env: HdEnv) -> None:
    ui_config(hd_env)
    linked = linked_worktree(hd_env)
    spawn_ok(hd_env, "d1", "des", "--cwd", str(linked))
    done_turn(
        hd_env,
        extra=(
            "Path('src').mkdir(exist_ok=True)\n"
            "Path('src/a.tsx').write_text('proposal\\n', encoding='utf-8')\n"
        ),
    )
    answered = hd_env.hd(
        "ask",
        "d1",
        "Goal: x\nScope: `src/a.tsx`\nCheck: `test -f src/a.tsx`",
        cwd=linked,
    )
    assert answered.returncode == 0, answered.output
    assert "exit=0" in answered.output
    assert hd_env.has_state("d1.check-exit")
    assert hd_env.hd("stop", "d1").returncode == 0
    spawn_ok(hd_env, "d1", "uc")
    hd_env.hook(
        "on-rpc-prompt",
        "turn(session, 'partial\\nSTATUS: done', 'error', 'overloaded')\n",
    )
    critic = hd_env.hd("ask", "d1", "Critique the screen.")
    assert critic.returncode == 0, critic.output
    assert "STATUS: provider_error" in critic.output
    entry = last_ask(hd_env, "d1")
    assert entry["role"] == "ui-critic"
    assert not entry["check_exit"]
    assert not hd_env.has_state("d1.check-exit")
    assert not hd_env.has_state("d1.check-out")


def test_ui_docs_contracts_copied_skill_without_install(tmp_path: Path) -> None:
    copy = copied_skill(tmp_path.resolve() / "elsewhere" / "skills" / "herdr-delegate")
    assert not (copy.parents[1] / "INSTALL.md").exists()
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            str(copy / "tests" / "test_ui_roles.py") + "::test_ui_docs_contracts",
        ],
        cwd=str(copy),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
