"""Subprocess-level ports of the hd Bash cases that survive the Python cutover.

Every test drives the real ``skills/herdr-delegate/hd`` executable with the
Python fake ``pi --mode rpc`` CLI from ``tests/pyfake`` as its worker channel.
The docstring of each test names the legacy ``run_case`` it replaces:

* ``test_env.sh``: env_outside_herdr, env_foreign_pane (2 cases)
* ``test_spawn.sh``: 40 cases, names preserved
* ``test_place.sh``: place_agent_in_worktree_workspace,
  place_unknown_worktree_in_lead_workspace, place_two_by_two_grid,
  place_reuses_freed_slot (4 cases)
* ``test_note.sh``: note_journal (1 case)

The remaining legacy cases live in ``test_skill_contracts.py`` (hygiene and
skill paths) and ``tests/test_skill_frontmatter.py`` (cross-skill frontmatter).
The ``test_pyfake_*`` tests at the end pin the fake CLI contract those ports and
the future ask/gates ports rely on.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import HdEnv, Run, copied_skill

SKILL = Path(__file__).resolve().parents[1]


def assert_no_pane_calls(env: HdEnv) -> None:
    assert env.pane_calls() == 0


def write_pi_models(env: HdEnv, text: str) -> None:
    (env.fake / "pi-models").write_text(text, encoding="utf-8")


def tools_argument(start_args: str) -> str:
    match = re.search(r"--tools (\S+)", start_args)
    assert match is not None, f"no --tools in {start_args}"
    return match.group(1)


def configure_advisor(env: HdEnv) -> None:
    env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "advisor": {
                    "role": "advisor",
                    "harness": "pi",
                    "model": "prov/m1",
                    "fallback": [],
                }
            },
        }
    )


def test_worktree_spawn_passes_worktree_env_to_worker(hd_env: HdEnv) -> None:
    harness = "pi"
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    root = Path(created.output.strip())
    sub = root / "subdir"
    sub.mkdir()
    for name, args in (("w1", ("--wt", "feat-a")), ("w2", ("--cwd", str(sub)))):
        result = hd_env.hd("spawn", name, "worker", "--agent", harness, *args)
        assert result.returncode == 0, result.output
    expected = {
        "HD_MAIN_ROOT": str(hd_env.repo.resolve()),
        "HD_WORKTREE_BRANCH": "feat-a",
        "HD_WORKTREE_NAME": "feat-a",
        "HD_WORKTREE_PATH": str(root),
        "HD_WORKTREE_SLOT": "1",
    }
    for name in ("w1", "w2"):
        recorded = json.loads((hd_env.agent_dir(name) / "env.json").read_text(encoding="utf-8"))
        for key, value in expected.items():
            assert recorded[key] == value
    assert hd_env.hd("stop", "w1").returncode == 0
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    recorded = json.loads((hd_env.agent_dir("w1") / "env.json").read_text(encoding="utf-8"))
    for key, value in expected.items():
        assert recorded[key] == value
    assert hd_env.hd("stop", "w1").returncode == 0
    refused = hd_env.hd("resume", "w1", "--cwd", str(sub))
    assert refused.returncode == 1, refused.output
    assert "pi --session pins the original cwd" in refused.output
    resumed = hd_env.hd("resume", "w1", "--cwd", str(root))
    assert resumed.returncode == 0, resumed.output


# --- test_env.sh -----------------------------------------------------------


def test_env_unconfigured_fails_stateful_ls(hd_env: HdEnv) -> None:
    """No HD_SESSION/HC_TERMINAL_ID/HERDR_PANE_ID: ls fails naming HD_SESSION."""
    result = hd_env.hd(
        "ls",
        env={"HD_SESSION": None, "HC_TERMINAL_ID": None, "HERDR_PANE_ID": None},
    )
    assert result.returncode == 1
    assert "HD_SESSION=<id>" in result.output


def test_env_invalid_hd_session_fails_without_writes(hd_env: HdEnv) -> None:
    result = hd_env.hd("ls", env={"HD_SESSION": "a..b"})
    assert result.returncode == 1
    assert "invalid HD_SESSION" in result.output
    assert not (hd_env.run_root / "sessions" / "s_a..b").exists()


# --- test_spawn.sh ---------------------------------------------------------


def test_spawn_model_and_thinking(hd_env: HdEnv) -> None:
    """run_case spawn_model_and_thinking (test_spawn.sh)."""
    hd_env.write_config({"default": {"harness": "pi", "model": "prov/m1", "thinking": "high"}})
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert hd_env.calls()
    args = hd_env.start_args("w1")
    assert "--model prov/m1" in args
    assert "--thinking high" in args
    assert "--mode rpc" in args
    assert f"--append-system-prompt {SKILL / 'roles' / 'worker.md'}" in args
    assert f"--append-system-prompt {SKILL / 'roles' / '_envelope.md'}" in args
    assert "--tools read,grep,find,ls,bash,edit,write,tool_search,codemode" in args
    assert "builtin:codemode" in args


def test_spawn_model_near_miss_refused(hd_env: HdEnv) -> None:
    """run_case spawn_model_near_miss_refused (test_spawn.sh)."""
    write_pi_models(hd_env, "prov vendor/m1\nprov vendor/m1-ultrafast\nother m2\n")
    result = hd_env.hd("spawn", "w1", "worker", "--model", "prov/m1")
    assert result.returncode == 1
    assert "no exact model prov/m1" in result.output
    assert "prov/vendor/m1" in result.output
    assert "prov/vendor/m1-ultrafast" in result.output
    assert "other/m2" not in result.output
    assert not (hd_env.fake / "agents").exists()


def test_spawn_model_exact_accepted(hd_env: HdEnv) -> None:
    """run_case spawn_model_exact_accepted (test_spawn.sh)."""
    write_pi_models(hd_env, "prov vendor/m1\nprov vendor/m1-ultrafast\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"pi_extensions": ["/x/provider.ts"]}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker", "--model", "prov/vendor/m1")
    assert result.returncode == 0, result.output
    assert "--model prov/vendor/m1" in hd_env.start_args("w1")
    assert "-e /x/provider.ts" in (hd_env.fake / "pi.calls").read_text(encoding="utf-8")

    second = hd_env.hd("spawn", "w2", "worker", "--model", "vendor/m1:high")
    assert second.returncode == 0, second.output


def test_spawn_default_model_near_miss_refused(hd_env: HdEnv) -> None:
    """run_case spawn_default_model_near_miss_refused (test_spawn.sh)."""
    write_pi_models(hd_env, "prov vendor/m1-fast\n")
    hd_env.write_config({"default": {"harness": "pi", "model": "prov/vendor/m1"}})
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert "prov/vendor/m1-fast" in result.output


def test_spawn_no_model(hd_env: HdEnv) -> None:
    """run_case spawn_no_model (test_spawn.sh)."""
    hd_env.write_config({"default": {"harness": "pi"}})
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert "worker" in result.output
    assert str(hd_env.config_path) in result.output
    assert_no_pane_calls(hd_env)
    assert not (hd_env.fake / "agents").exists()


def test_spawn_no_harness(hd_env: HdEnv) -> None:
    """run_case spawn_no_harness (test_spawn.sh)."""
    hd_env.write_config({"default": {"model": "prov/m1"}})
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert "worker" in result.output
    assert "harness" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_env_refused(hd_env: HdEnv) -> None:
    """run_case spawn_env_refused (test_spawn.sh)."""
    result = hd_env.hd("spawn", "w1", "worker", env={"HD_MODEL": "prov/m1"})
    assert result.returncode == 1
    assert "HD_MODEL" in result.output
    assert str(hd_env.config_path) in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_env_empty_refused(hd_env: HdEnv) -> None:
    """run_case spawn_env_empty_refused (test_spawn.sh)."""
    result = hd_env.hd("spawn", "w1", "worker", env={"HD_MODEL": ""})
    assert result.returncode == 1
    assert "HD_MODEL" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_env_thinking_empty_refused(hd_env: HdEnv) -> None:
    """run_case spawn_env_thinking_empty_refused (test_spawn.sh)."""
    result = hd_env.hd("spawn", "w1", "worker", env={"HD_THINKING": ""})
    assert result.returncode == 1
    assert "HD_THINKING" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_bad_json(hd_env: HdEnv) -> None:
    """run_case spawn_bad_json (test_spawn.sh)."""
    hd_env.write_config_text("{\n")
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert str(hd_env.config_path) in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_config_two_values(hd_env: HdEnv) -> None:
    """run_case spawn_config_two_values (test_spawn.sh)."""
    hd_env.write_config_text('{"default":{"harness":"pi","model":"prov/m1"}}\nnull\n')
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert str(hd_env.config_path) in result.output
    assert "is not valid JSON" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_config_empty(hd_env: HdEnv) -> None:
    """run_case spawn_config_empty (test_spawn.sh)."""
    hd_env.write_config_text("")
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert "is not valid JSON" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_missing_config(hd_env: HdEnv) -> None:
    """run_case spawn_missing_config (test_spawn.sh)."""
    missing = hd_env.root / "missing-config.json"
    result = hd_env.hd("spawn", "w1", "worker", env={"HD_CONFIG": str(missing)})
    assert result.returncode == 1
    assert str(missing) in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_hd_config_path(hd_env: HdEnv) -> None:
    """run_case spawn_hd_config_path (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    first = hd_env.root / "first-config.json"
    second = hd_env.root / "second-config.json"
    first.write_text('{"default":{"harness":"pi","model":"prov/m1"}}\n', encoding="utf-8")
    second.write_text('{"default":{"harness":"pi","model":"prov/m2"}}\n', encoding="utf-8")
    result = hd_env.hd("spawn", "w1", "worker", env={"HD_CONFIG": str(second)})
    assert result.returncode == 0, result.output
    assert "--model prov/m2" in hd_env.start_args("w1")


def test_spawn_unknown_slot(hd_env: HdEnv) -> None:
    """run_case spawn_unknown_slot (test_spawn.sh)."""
    result = hd_env.hd("spawn", "x", "nosuch")
    assert result.returncode == 1
    assert "unknown slot" in result.output
    assert "nosuch" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_slot_model(hd_env: HdEnv) -> None:
    """run_case spawn_slot_model (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"model": "prov/m2"}},
        }
    )
    worker = hd_env.hd("spawn", "w1", "worker")
    assert worker.returncode == 0, worker.output
    assert "--model prov/m2" in hd_env.start_args("w1")
    scout = hd_env.hd("spawn", "s1", "scout")
    assert scout.returncode == 0, scout.output
    assert "--model prov/m1" in hd_env.start_args("s1")


def test_spawn_slot_harness_retired_refused(hd_env: HdEnv) -> None:
    """run_case spawn_slot_harness (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"harness": "codex", "model": "gpt-x"}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1, result.output
    assert '"pi"' in result.output
    assert hd_env.pane_calls() == 0


def test_spawn_custom_slot(hd_env: HdEnv) -> None:
    """run_case spawn_custom_slot (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"review-a": {"role": "scout", "model": "prov/m2"}},
        }
    )
    result = hd_env.hd("spawn", "rv", "review-a")
    assert result.returncode == 0, result.output
    assert f"--append-system-prompt {SKILL / 'roles' / 'scout.md'}" in hd_env.start_args("rv")
    assert "--model prov/m2" in hd_env.start_args("rv")


def test_spawn_slot_flags(hd_env: HdEnv) -> None:
    """run_case spawn_slot_flags (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"model": "prov/m2"}},
        }
    )
    first = hd_env.hd("spawn", "w1", "worker", "--model", "prov/m1", "--thinking", "low")
    assert first.returncode == 0, first.output
    assert "--model prov/m1" in hd_env.start_args("w1")
    assert "--thinking low" in hd_env.start_args("w1")
    second = hd_env.hd("spawn", "w2", "worker")
    assert second.returncode == 0, second.output
    assert "--model prov/m2" in hd_env.start_args("w2")
    assert "--thinking" not in hd_env.start_args("w2")


def test_spawn_slot_default_role(hd_env: HdEnv) -> None:
    """run_case spawn_slot_default_role (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1", "role": "worker"},
            "slots": {"custom": {}},
        }
    )
    custom = hd_env.hd("spawn", "w", "custom")
    assert custom.returncode == 0, custom.output
    assert f"--append-system-prompt {SKILL / 'roles' / 'worker.md'}" in hd_env.start_args("w")
    scout = hd_env.hd("spawn", "s", "scout")
    assert scout.returncode == 0, scout.output
    assert f"--append-system-prompt {SKILL / 'roles' / 'scout.md'}" in hd_env.start_args("s")


def test_spawn_fallback_model_refused(hd_env: HdEnv) -> None:
    """run_case spawn_fallback_model_refused (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/nope"}]}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 1
    assert "prov/nope" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_researcher_extensions(hd_env: HdEnv) -> None:
    """run_case spawn_researcher_extensions (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"researcher": {"harness": "pi", "model": "prov/m1"}},
        }
    )
    refused = hd_env.hd("spawn", "rs", "researcher")
    assert refused.returncode == 1
    assert "pi_extensions" in refused.output
    assert_no_pane_calls(hd_env)
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "researcher": {
                    "harness": "pi",
                    "model": "prov/m1",
                    "pi_extensions": ["/x/web.ts"],
                }
            },
        }
    )
    accepted = hd_env.hd("spawn", "rs", "researcher")
    assert accepted.returncode == 0, accepted.output
    assert "-e /x/web.ts" in hd_env.start_args("rs")


def test_spawn_provider_extension(hd_env: HdEnv) -> None:
    """run_case spawn_provider_extension (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\ncc m9\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"model": "cc/m9"}},
            "providers": {"cc": {"pi_extension": "/x/cc.ts"}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert "-e /x/cc.ts" in hd_env.start_args("w1")
    assert "-e /x/cc.ts" in (hd_env.fake / "pi.calls").read_text(encoding="utf-8")


def test_spawn_provider_extension_fallback(hd_env: HdEnv) -> None:
    """run_case spawn_provider_extension_fallback (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\ncc m9\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "cc/m9"}]}},
            "providers": {"cc": {"pi_extension": "/x/cc.ts"}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert hd_env.start_args("w1").count("-e /x/cc.ts") == 1


def test_spawn_tilde_extension(hd_env: HdEnv) -> None:
    """run_case spawn_tilde_extension (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"pi_extensions": ["~/x.ts"]}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert f"-e {hd_env.home}/x.ts" in hd_env.start_args("w1")


def test_spawn_records(hd_env: HdEnv) -> None:
    """run_case spawn_records (test_spawn.sh)."""
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert hd_env.run_entry("slot").read_text(encoding="utf-8").strip() == "worker"
    assert hd_env.run_entry("fallback").read_text(encoding="utf-8").strip() == "[]"


def test_spawn_resume_keeps_slot(hd_env: HdEnv) -> None:
    """run_case spawn_resume_keeps_slot (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"model": "prov/m2", "pi_extensions": ["/x/resume.ts"]}},
        }
    )
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    assert "-e /x/resume.ts" in hd_env.start_args("w1")
    stopped = hd_env.hd("stop", "w1")
    assert stopped.returncode == 0, stopped.output
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert "--model prov/m2" in hd_env.start_args("w1")
    assert "-e /x/resume.ts" in hd_env.start_args("w1")


def test_spawn_resume_when_slot_gone(hd_env: HdEnv) -> None:
    """run_case spawn_resume_when_slot_gone (test_spawn.sh)."""
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"custom": {"role": "worker", "model": "prov/m2"}},
        }
    )
    spawned = hd_env.hd("spawn", "w1", "custom")
    assert spawned.returncode == 0, spawned.output
    assert "--model prov/m2" in hd_env.start_args("w1")
    stopped = hd_env.hd("stop", "w1")
    assert stopped.returncode == 0, stopped.output
    hd_env.write_config({"default": {"harness": "pi", "model": "prov/m1"}})
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert "--model prov/m2" in hd_env.start_args("w1")
    assert f"--append-system-prompt {SKILL / 'roles' / 'worker.md'}" in hd_env.start_args("w1")


def test_spawn_ls_model(hd_env: HdEnv) -> None:
    """run_case spawn_ls_model (test_spawn.sh)."""
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    result = hd_env.hd("ls")
    assert result.returncode == 0, result.output
    line = next(line for line in result.output.splitlines() if line.startswith("w1 "))
    assert line.endswith(" model=prov/m1")


def test_spawn_extensions_and_scout(hd_env: HdEnv) -> None:
    """run_case spawn_extensions_and_scout (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"pi_extensions": ["/x/a.ts", "/x/b.ts"]}},
        }
    )
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    args = hd_env.start_args("w1")
    assert "-e /x/a.ts" in args
    assert "-e /x/b.ts" in args

    scout = hd_env.hd("spawn", "sc", "scout")
    assert scout.returncode == 0, scout.output
    assert hd_env.calls()
    scout_args = hd_env.start_args("sc")
    assert "roles/scout.md" in scout_args
    tools = tools_argument(scout_args)
    assert "edit" not in tools.split(",")
    assert "write" in tools.split(",")
    assert "codemode" in tools.split(",")
    assert "builtin:codemode" in scout_args


def test_spawn_reviewer_pi_tools(hd_env: HdEnv) -> None:
    """run_case spawn_reviewer_pi_tools (test_spawn.sh)."""
    result = hd_env.hd("spawn", "rv", "reviewer")
    assert result.returncode == 0, result.output
    assert hd_env.calls()
    args = hd_env.start_args("rv")
    assert f"--append-system-prompt {SKILL / 'roles' / 'reviewer.md'}" in args
    assert "--tools read,grep,find,ls,bash,write,tool_search,codemode" in args
    tools = tools_argument(args)
    assert tools == "read,grep,find,ls,bash,write,tool_search,codemode"
    assert "edit" not in tools.split(",")
    assert "builtin:codemode" in args


@pytest.mark.parametrize(
    ("role", "tools"),
    [
        ("sidekick", "read,grep,find,ls,bash,edit,write,tool_search,codemode"),
        ("worker", "read,grep,find,ls,bash,edit,write,tool_search,codemode"),
        ("scout", "read,grep,find,ls,bash,write,tool_search,codemode"),
        ("reviewer", "read,grep,find,ls,bash,write,tool_search,codemode"),
    ],
)
def test_spawn_pi_tools_and_codemode_extension(hd_env: HdEnv, role: str, tools: str) -> None:
    spawned = hd_env.hd("spawn", "w1", role)
    assert spawned.returncode == 0, spawned.output
    args = hd_env.start_args("w1")
    assert tools_argument(args) == tools
    assert "builtin:codemode" in args


def test_spawn_advisor_requires_a_configured_slot(hd_env: HdEnv) -> None:
    refused = hd_env.hd("spawn", "adv", "advisor")
    assert refused.returncode != 0
    assert "unknown slot advisor" in refused.output
    assert not hd_env.has_state("adv.role")
    assert_no_pane_calls(hd_env)


def test_spawn_advisor_pi_without_extensions(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    spawned = hd_env.hd("spawn", "adv", "advisor")
    assert spawned.returncode == 0, spawned.output
    assert "spawned adv role=advisor" in spawned.output
    args = hd_env.start_args("adv")
    assert f"--append-system-prompt {SKILL / 'roles' / 'advisor.md'}" in args
    assert tools_argument(args) == "read,grep,find,ls,bash,write,tool_search,codemode"
    assert "-e builtin:mcp -e builtin:tool-search -e builtin:codemode" in args
    assert "web_search" not in args
    assert "fetch_content" not in args
    argv = json.loads((hd_env.agent_dir("adv") / "argv.json").read_text(encoding="utf-8"))
    extensions = [argv[i + 1] for i, v in enumerate(argv) if v == "-e"]
    assert extensions == ["builtin:mcp", "builtin:tool-search", "builtin:codemode"]


def test_spawn_missing_cwd(hd_env: HdEnv) -> None:
    """run_case spawn_missing_cwd (test_spawn.sh)."""
    missing = hd_env.repo / "missing"
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(missing), timeout=30)
    assert result.returncode == 1
    assert "no such directory" in result.output


def test_spawn_without_md5_helpers_still_spawns(hd_env: HdEnv) -> None:
    """Session scoping needs no md5 helper binaries on PATH."""
    narrow = hd_env.root / "narrow-bin"
    narrow.mkdir()
    for name in ("git", "python3"):
        located = shutil.which(name, path=hd_env.env["PATH"])
        assert located is not None, name
        (narrow / name).symlink_to(located)
    path = os.pathsep.join([str(narrow), str(Path(__file__).resolve().parent / "pyfake")])
    assert shutil.which("md5sum", path=path) is None
    assert shutil.which("md5", path=path) is None
    result = hd_env.hd("spawn", "w1", "worker", env={"PATH": path})
    assert result.returncode == 0, result.output
    assert hd_env.agent_dirs("w1")


def test_spawn_slot_suffix_in_spawn_and_ls(hd_env: HdEnv) -> None:
    """run_case spawn_slot_suffix_in_spawn_and_ls (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"skeptic": {"role": "reviewer", "model": "prov/m1"}},
        }
    )
    spawned = hd_env.hd("spawn", "sk", "skeptic")
    assert spawned.returncode == 0, spawned.output
    assert "role=reviewer slot=skeptic" in spawned.output

    listed = hd_env.hd("ls")
    assert listed.returncode == 0, listed.output
    sk_line = next(line for line in listed.output.splitlines() if line.startswith("sk "))
    assert "reviewer slot=skeptic" in sk_line

    worker = hd_env.hd("spawn", "w1", "worker")
    assert worker.returncode == 0, worker.output
    assert "role=worker" in worker.output
    assert "slot=" not in worker.output

    again = hd_env.hd("ls")
    assert again.returncode == 0, again.output
    w1_line = next(line for line in again.output.splitlines() if line.startswith("w1 "))
    assert "slot=" not in w1_line


# --- test_place.sh ---------------------------------------------------------


def test_worktree_usage_and_workflow_docs(hd_env: HdEnv) -> None:
    usage = hd_env.hd()
    assert "--wt NAME" in usage.output
    skill = (SKILL / "SKILL.md").read_text()
    for value in (
        "## Worktrees",
        "hd wt create",
        "hd wt setup",
        "hd wt ls",
        "hd wt rm",
        ".llstack/wt-setup",
        ".llstack/wt-teardown",
    ):
        assert value in skill
    install = (SKILL.parents[1] / "INSTALL.md").read_text()
    assert "- Worktree hooks:" in install.split("## Workflow", 1)[1]


def test_worktree_unmanaged_spawn_has_no_env(hd_env: HdEnv) -> None:
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(hd_env.repo))
    assert result.returncode == 0, result.output
    recorded = json.loads((hd_env.agent_dir("w1") / "env.json").read_text(encoding="utf-8"))
    assert "HD_WORKTREE_NAME" not in recorded


# --- test_note.sh ----------------------------------------------------------


def test_note_journal(hd_env: HdEnv) -> None:
    """run_case note_journal (test_note.sh)."""
    result = hd_env.hd("note", "w1", "root cause")
    assert result.returncode == 0, result.output
    journal = hd_env.run_root / "journal.jsonl"
    assert journal.is_file()
    lines = journal.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["event"] == "note"
    assert entry["text"] == "root cause"
    assert re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{4}", entry["ts"]
    ), entry["ts"]


def test_friction_journal(hd_env: HdEnv) -> None:
    """Record lead-side friction without an agent or a pane."""
    result = hd_env.hd("friction", "brief gate rejected Removes")
    assert result.returncode == 0, result.output
    assert result.output.strip() == f"recorded friction in {hd_env.run_root / 'journal.jsonl'}"
    entries = hd_env.journal_entries()
    assert len(entries) == 1
    entry = entries[0]
    assert entry["event"] == "friction"
    assert entry["text"] == "brief gate rejected Removes"
    assert entry["project"] == str(hd_env.repo)
    assert "name" not in entry
    assert re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}[+-][0-9]{4}", entry["ts"]
    ), entry["ts"]
    assert_no_pane_calls(hd_env)


def test_friction_requires_non_blank_text(hd_env: HdEnv) -> None:
    for argv in (("friction",), ("friction", "  "), ("friction", "a", "b")):
        result = hd_env.hd(*argv)
        assert result.returncode == 2
        assert "hd friction <text>" in result.output
    assert not (hd_env.run_root / "journal.jsonl").exists()


def test_note_and_friction_strict_cli(hd_env: HdEnv) -> None:
    bad_argv = [
        ("note", "", "x"),
        ("note", "w1", "   "),
        ("note", "w1", "a", "b"),
        ("friction", "--bad", "x"),
        ("friction", "--kind", "a", "--kind", "b", "x"),
        ("friction", "--kind", "   ", "x"),
        ("friction", "a", "b"),
    ]
    for argv in bad_argv:
        result = hd_env.hd(*argv)
        assert result.returncode == 2, (argv, result.output)
        assert "hd friction <text>" in result.output
    assert not (hd_env.run_root / "journal.jsonl").exists()


def test_friction_flags_double_dash_and_v2_fields(hd_env: HdEnv) -> None:
    env = {"HD_HOST": "pc-test"}
    branch = hd_env.git("branch", "--show-current").stdout.strip()
    results = [
        hd_env.hd("friction", "--kind", "gate", "--agent", "w1", "msg", env=env),
        hd_env.hd("friction", "msg", "--kind", "gate", env=env),
        hd_env.hd("friction", "--", "--slow", env=env),
    ]
    for result in results:
        assert result.returncode == 0, result.output
    entries = hd_env.journal_entries()
    assert len(entries) == 3
    assert entries[0]["text"] == "msg"
    assert entries[0]["name"] == "w1"
    assert entries[0]["kind"] == "gate"
    assert entries[1]["text"] == "msg"
    assert "name" not in entries[1]
    assert entries[1]["kind"] == "gate"
    assert entries[2]["text"] == "--slow"
    assert "name" not in entries[2]
    assert "kind" not in entries[2]
    assert len({entry["event_id"] for entry in entries}) == 3
    for entry in entries:
        assert entry["v"] == 2
        assert re.fullmatch(r"[0-9a-f]{32}", entry["event_id"])
        assert entry["host"] == "pc-test"
        assert entry["lead_session"] == "h1_test_p0"
        assert entry["repo_root"] == str(hd_env.repo)
        assert entry["branch"] == branch


def test_friction_in_linked_worktree_records_main_repo_and_branch(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    worktree = Path(created.output.strip())
    result = hd_env.hd("friction", "slow", cwd=worktree)
    assert result.returncode == 0, result.output
    [entry] = hd_env.journal_entries()
    assert entry["repo_root"] == str(hd_env.repo)
    assert entry["branch"] == "feat-a"


def test_note_friction_unwritable_journal(hd_env: HdEnv) -> None:
    (hd_env.run_root / "journal.jsonl").mkdir(parents=True)
    friction = hd_env.hd("friction", "x")
    assert friction.returncode == 1
    assert "failed to append friction to journal" in friction.output
    note = hd_env.hd("note", "w1", "x")
    assert note.returncode == 1
    assert "failed to append note to journal" in note.output


def test_stop_completes_under_held_journal_lock(hd_env: HdEnv) -> None:
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    run_dir = hd_env.run_dir
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "w1.ask-start").write_text("1700000000\n", encoding="utf-8")
    fd = os.open(hd_env.run_root / ".journal.flock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        stopped = hd_env.hd("stop", "w1")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert stopped.returncode == 0, stopped.output
    assert "failed to append ask to journal" in stopped.output
    assert (run_dir / "w1.ask-end").is_file()
    again = hd_env.hd("stop", "w1")
    assert again.returncode == 0, again.output
    entries = hd_env.journal_entries()
    assert [e for e in entries if e.get("status") == "STATUS: stopped"] == []


def test_friction_and_rejected_documentation() -> None:
    delegate = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert 'hd friction "<what got in the way>"' in delegate
    assert 'event: "rejected"' in delegate
    assert "without an agent name" in delegate


# --- fake CLI contract -----------------------------------------------------


def test_pyfake_clis_are_stdlib_python_shims() -> None:
    """The fakes are executable python3 shims with no external JSON tooling."""
    for name in ("pi",):
        path = SKILL / "tests" / "pyfake" / name
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        assert first_line == "#!/usr/bin/env python3", name
        assert os.access(path, os.X_OK), name


def test_pyfake_pi_lists_models_and_logs_calls(hd_env: HdEnv) -> None:
    """pi --list-models reads pi-models, logs argv, and rejects other calls."""
    default = hd_env.pi("--list-models")
    assert default.returncode == 0, default.stderr
    assert default.stdout.splitlines() == [
        "provider  model  context  max-out  thinking  images",
        "prov  m1  1M  64K  yes  yes",
    ]
    (hd_env.fake / "pi-models").write_text("prov m1\ncc m9\n", encoding="utf-8")
    listed = hd_env.pi("-e", "/x/cc.ts", "--list-models")
    assert listed.returncode == 0, listed.stderr
    assert listed.stdout.splitlines()[1:] == [
        "prov  m1  1M  64K  yes  yes",
        "cc  m9  1M  64K  yes  yes",
    ]
    assert (hd_env.fake / "pi.calls").read_text(encoding="utf-8") == (
        "--list-models\n-e /x/cc.ts --list-models\n"
    )
    unsupported = hd_env.pi("--prompt", "hi")
    assert unsupported.returncode == 2
    assert "fake pi: unsupported call: --prompt hi" in unsupported.stderr


@pytest.mark.parametrize("name", ["pi"])
def test_pyfake_requires_fake_dir(hd_env: HdEnv, name: str) -> None:
    """The fake refuses to run without FAKE_DIR, like the Bash originals."""
    executable = Path(__file__).resolve().parent / "pyfake" / name
    result = subprocess.run(
        [str(executable)],
        cwd=str(hd_env.repo),
        env=hd_env.child_env({"FAKE_DIR": None}),
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1
    assert "FAKE_DIR is not set" in result.stderr


def test_copied_skill_spawns_with_its_own_roles(hd_env: HdEnv) -> None:
    """The e2e seam also works from a skill copy outside the repository."""
    copy = copied_skill(hd_env.root / "elsewhere" / "skills" / "herdr-delegate")
    result = hd_env.hd("spawn", "w1", "worker", executable=copy / "hd")
    assert result.returncode == 0, result.output
    args = hd_env.start_args("w1")
    assert f"--append-system-prompt {copy / 'roles' / 'worker.md'}" in args
    assert f"--append-system-prompt {copy / 'roles' / '_envelope.md'}" in args


def test_run_output_is_merged(hd_env: HdEnv) -> None:
    """The runner mirrors hd_run: stdout and stderr arrive together."""
    run: Run = hd_env.hd(
        "ls", env={"HD_SESSION": None, "HC_TERMINAL_ID": None, "HERDR_PANE_ID": None}
    )
    assert run.returncode == 1
    assert run.output.startswith("hd: ")
    assert "Traceback" not in run.output


def test_spawn_pi_slot_with_unused_retired_slot(hd_env: HdEnv) -> None:
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"old": {"harness": "zcode", "model": "prov/m9"}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert "--mode rpc" in hd_env.start_args("w1")


def test_spawn_agent_pi_overrides_retired_default(hd_env: HdEnv) -> None:
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {
                "harness": "codex",
                "model": "gpt-x",
                "fallback": [{"model": "prov/m2"}],
            }
        }
    )
    result = hd_env.hd("spawn", "w1", "worker", "--agent", "pi", "--model", "prov/m1")
    assert result.returncode == 0, result.output
    assert "--mode rpc" in hd_env.start_args("w1")
    assert "--model prov/m1" in hd_env.start_args("w1")


@pytest.mark.parametrize("agent", ["codex", "zcode"])
def test_spawn_retired_agent_refused_without_state(hd_env: HdEnv, agent: str) -> None:
    result = hd_env.hd("spawn", "w1", "worker", "--agent", agent, "--model", "prov/m1")
    assert result.returncode == 1, result.output
    assert '"pi"' in result.output
    assert "pi-only" in result.output
    assert f"--agent {agent}" in result.output
    assert 'change its "harness" to "pi" in that config' not in result.output
    assert hd_env.pane_calls() == 0
    assert list(hd_env.run_dir.glob("w1.*")) == []


def test_spawn_retired_slot_and_fallback_refused_without_state(hd_env: HdEnv) -> None:
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"harness": "zcode", "model": "prov/m2"}},
        }
    )
    refused = hd_env.hd("spawn", "w1", "worker")
    assert refused.returncode == 1, refused.output
    assert '"pi"' in refused.output
    assert str(hd_env.config_path) in refused.output
    assert hd_env.pane_calls() == 0
    assert list(hd_env.run_dir.glob("w1.*")) == []

    hd_env.write_config(
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"harness": "codex", "model": "gpt-x"}],
            }
        }
    )
    refused = hd_env.hd("spawn", "w2", "worker")
    assert refused.returncode == 1, refused.output
    assert '"pi"' in refused.output
    assert hd_env.pane_calls() == 0
    assert list(hd_env.run_dir.glob("w2.*")) == []


@pytest.mark.parametrize(("name", "agent"), [("old1", "codex"), ("old2", "zcode")])
def test_resume_retired_agent_refused_state_unchanged(hd_env: HdEnv, name: str, agent: str) -> None:
    spawned = hd_env.hd("spawn", name, "worker")
    assert spawned.returncode == 0, spawned.output
    assert hd_env.hd("stop", name).returncode == 0
    agent_file = hd_env.run_dir / f"{name}.agent"
    agent_file.write_text(agent + "\n", encoding="utf-8")
    before = {
        path.name: path.read_bytes()
        for path in sorted(hd_env.run_dir.glob(f"{name}.*"))
        if path.is_file()
    }
    assert before[f"{name}.agent"] == (agent + "\n").encode()
    refused = hd_env.hd("resume", name)
    assert refused.returncode == 1, refused.output
    assert '"pi"' in refused.output
    after = {
        path.name: path.read_bytes()
        for path in sorted(hd_env.run_dir.glob(f"{name}.*"))
        if path.is_file()
    }
    assert after == before


def test_resume_does_not_restore_retired_saved_fallback(hd_env: HdEnv) -> None:
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"model": "prov/m2"}],
            }
        }
    )
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    assert hd_env.hd("stop", "w1").returncode == 0
    fallback_file = hd_env.run_entry("fallback")
    fallback_file.write_text(
        '[{"harness":"codex","model":"old","thinking":""}]\n', encoding="utf-8"
    )
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    restored = fallback_file.read_text(encoding="utf-8")
    assert "codex" not in restored
    entries = json.loads(restored)
    assert entries == [{"harness": "pi", "model": "prov/m2", "thinking": ""}]


def test_resume_keeps_exhausted_empty_saved_fallback(hd_env: HdEnv) -> None:
    write_pi_models(hd_env, "prov m1\nprov m2\n")
    hd_env.write_config(
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"model": "prov/m2"}],
            }
        }
    )
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    assert hd_env.hd("stop", "w1").returncode == 0
    fallback_file = hd_env.run_entry("fallback")
    fallback_file.write_text("[]\n", encoding="utf-8")
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert json.loads(fallback_file.read_text(encoding="utf-8")) == []


def test_spawn_designer_linked_worktree_and_pi_fallback_chain(hd_env: HdEnv) -> None:
    write_pi_models(hd_env, "prov m1\nprov m2\nprov strong\n")
    hd_env.write_config(
        {
            "default": {
                "harness": "pi",
                "model": "prov/m1",
                "fallback": [{"model": "prov/m2"}],
            },
            "slots": {
                "des": {"role": "designer", "harness": "pi", "model": "prov/strong"},
            },
        }
    )
    created = hd_env.hd("wt", "create", "ui-wt")
    assert created.returncode == 0, created.output
    designer = hd_env.hd("spawn", "d1", "des", "--wt", "ui-wt")
    assert designer.returncode == 0, designer.output
    assert "--mode rpc" in hd_env.start_args("d1")
    worker = hd_env.hd("spawn", "w2", "worker")
    assert worker.returncode == 0, worker.output
    assert "--mode rpc" in hd_env.start_args("w2")
    assert "--model prov/m1" in hd_env.start_args("w2")
