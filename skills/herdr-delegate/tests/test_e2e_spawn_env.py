"""Subprocess-level ports of the hd Bash cases that survive the Python cutover.

Every test drives the real ``skills/herdr-delegate/hd`` executable with the
Python fake ``herdr``/``pi`` CLIs from ``tests/pyfake`` as its Herdr channel.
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
the future ask/gates/zcode ports rely on.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from conftest import HdEnv, Run, copied_skill

SKILL = Path(__file__).resolve().parents[1]
TAG = hashlib.md5(b"test:p0").hexdigest()[:4]


def target(name: str) -> str:
    return f"{name}-{TAG}"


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


def normalized_calls(env: HdEnv, *prefix: str, drop: tuple[str, ...] = ()) -> list[list[str]]:
    calls: list[list[str]] = []
    for call in env.calls_matching(*prefix):
        kept: list[str] = []
        index = len(prefix)
        while index < len(call):
            if call[index] in drop:
                index += 2
                continue
            if call[index] == "--no-focus":
                index += 1
                continue
            kept.append(call[index])
            index += 1
        calls.append(kept)
    return calls


def tab_workspaces(env: HdEnv) -> list[str]:
    workspaces: list[str] = []
    for call in env.calls_matching("tab", "create"):
        assert "--workspace" in call, call
        workspaces.append(call[call.index("--workspace") + 1])
    return workspaces


@pytest.mark.parametrize("harness", ["pi", "codex", "zcode"])
def test_worktree_spawn_tab_and_split_env(hd_env: HdEnv, harness: str) -> None:
    if harness == "zcode":
        from test_e2e_zcode import zcode_setup

        zcode_setup(hd_env)
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    root = Path(created.output.strip())
    sub = root / "subdir"
    sub.mkdir()
    for name, args in (("w1", ("--wt", "feat-a")), ("w2", ("--cwd", str(sub)))):
        result = hd_env.hd("spawn", name, "worker", "--agent", harness, *args)
        assert result.returncode == 0, result.output
    expected = [
        "HD_MAIN_ROOT=" + str(hd_env.repo.resolve()),
        "HD_WORKER=1",
        "HD_WORKTREE_BRANCH=feat-a",
        "HD_WORKTREE_NAME=feat-a",
        "HD_WORKTREE_PATH=" + str(root),
        "HD_WORKTREE_SLOT=1",
    ]

    def assert_env(call: list[str], values: list[str]) -> None:
        assert [call[i + 1] for i, value in enumerate(call) if value == "--env"] == values

    calls = hd_env.calls_matching("tab", "create") + hd_env.calls_matching("pane", "split")
    assert len(calls) == 2
    for call in calls:
        assert_env(call, expected)
    for pane in ("p1", "p2"):
        recorded = json.loads((hd_env.fake / "panes" / pane / "env.json").read_text())
        assert recorded == dict(item.split("=", 1) for item in expected)
    if harness == "codex":
        rollout = hd_env.root / "rollout.jsonl"
        rollout.write_text('{"type":"session_meta","payload":{"id":"test"}}\n')
        hd_env.run_entry("role").with_name("w1.rollout").write_text(str(rollout))
    assert hd_env.hd("stop", "w1").returncode == 0
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert_env(hd_env.calls_matching("pane", "split")[-1], expected)
    assert hd_env.hd("stop", "w1").returncode == 0
    if harness == "pi":
        splits_before = len(hd_env.calls_matching("pane", "split"))
        refused = hd_env.hd("resume", "w1", "--cwd", str(sub))
        assert refused.returncode == 1, refused.output
        assert "pi --session pins the original cwd" in refused.output
        assert len(hd_env.calls_matching("pane", "split")) == splits_before
        resumed = hd_env.hd("resume", "w1", "--cwd", str(root))
        assert resumed.returncode == 0, resumed.output
        assert_env(hd_env.calls_matching("pane", "split")[-1], expected)
    else:
        resumed = hd_env.hd("resume", "w1", "--cwd", str(sub))
        assert resumed.returncode == 0, resumed.output
        assert_env(hd_env.calls_matching("pane", "split")[-1], expected)
        assert hd_env.hd("stop", "w1").returncode == 0
        resumed = hd_env.hd("resume", "w1", "--cwd", str(hd_env.repo))
        assert resumed.returncode == 0, resumed.output
        assert_env(hd_env.calls_matching("pane", "split")[-1], ["HD_WORKER=1"])


def test_fallback_spawn_propagates_worker_env(hd_env: HdEnv) -> None:
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}]}},
        }
    )
    spawned = hd_env.hd("spawn", "w1", "worker")
    assert spawned.returncode == 0, spawned.output
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt < 3:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    answered = hd_env.hd("ask", "w1", "Do the work.")
    assert answered.returncode == 0, answered.output
    assert "--- fallback: prov/m1 → prov/m2: overloaded" in answered.output
    placements = hd_env.calls_matching("tab", "create") + hd_env.calls_matching("pane", "split")
    assert placements
    for call in placements:
        assert [call[i + 1] for i, value in enumerate(call) if value == "--env"] == ["HD_WORKER=1"]


# --- test_env.sh -----------------------------------------------------------


def test_env_outside_herdr(hd_env: HdEnv) -> None:
    """run_case env_outside_herdr (test_env.sh)."""
    result = hd_env.hd("ls", env={"HERDR_ENV": None})
    assert result.returncode == 1
    assert "not inside Herdr" in result.output


def test_env_foreign_pane(hd_env: HdEnv) -> None:
    """run_case env_foreign_pane (test_env.sh)."""
    other = subprocess.Popen(["sleep", "60"])
    try:
        pane = hd_env.fake / "panes" / "w9:p1"
        pane.mkdir(parents=True)
        (pane / "shell-pid").write_text(str(other.pid), encoding="utf-8")
        result = hd_env.hd("ls", env={"HERDR_PANE_ID": "w9:p1", "HERDR_WORKSPACE_ID": "w9"})
    finally:
        other.terminate()
        other.wait()
    assert result.returncode == 1
    assert "not this process's pane" in result.output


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
    assert "--kind pi" in args
    assert f"--append-system-prompt {SKILL / 'roles' / 'worker.md'}" in args
    assert f"--append-system-prompt {SKILL / 'roles' / '_envelope.md'}" in args
    assert "--tools read,grep,find,ls,bash,edit,write,tool_search,codemode" in args
    assert "-e builtin:codemode" in args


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


def test_spawn_slot_harness(hd_env: HdEnv) -> None:
    """run_case spawn_slot_harness (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"harness": "codex", "model": "gpt-x"}},
        }
    )
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert "--kind codex" in hd_env.start_args("w1")
    assert "-m gpt-x" in hd_env.start_args("w1")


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


def test_spawn_codex_role_refused(hd_env: HdEnv) -> None:
    """run_case spawn_codex_role_refused (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"sk": {"role": "sidekick", "harness": "codex", "model": "gpt-x"}},
        }
    )
    result = hd_env.hd("spawn", "x", "sk")
    assert result.returncode == 1
    assert "scout, reviewer or worker" in result.output
    assert_no_pane_calls(hd_env)


def test_spawn_fallback_codex_role_refused(hd_env: HdEnv) -> None:
    """run_case spawn_fallback_codex_role_refused (test_spawn.sh)."""
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"sidekick": {"fallback": [{"harness": "codex"}]}},
        }
    )
    result = hd_env.hd("spawn", "x", "sidekick")
    assert result.returncode == 1
    assert "scout, reviewer or worker" in result.output
    assert_no_pane_calls(hd_env)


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


def test_spawn_codex_thinking_max(hd_env: HdEnv) -> None:
    """run_case spawn_codex_thinking_max (test_spawn.sh)."""
    hd_env.write_config({"default": {"harness": "codex", "model": "gpt-x", "thinking": "max"}})
    result = hd_env.hd("spawn", "w1", "worker")
    assert result.returncode == 0, result.output
    assert 'model_reasoning_effort="xhigh"' in hd_env.start_args("w1")


def test_spawn_codex_thinking_default(hd_env: HdEnv) -> None:
    """run_case spawn_codex_thinking_default (test_spawn.sh)."""
    hd_env.write_config({"default": {"harness": "codex", "model": "gpt-x", "thinking": "low"}})
    first = hd_env.hd("spawn", "w1", "worker")
    assert first.returncode == 0, first.output
    assert 'model_reasoning_effort="low"' in hd_env.start_args("w1")
    hd_env.write_config({"default": {"harness": "codex", "model": "gpt-x"}})
    second = hd_env.hd("spawn", "w2", "worker")
    assert second.returncode == 0, second.output
    assert "model_reasoning_effort" not in hd_env.start_args("w2")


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
    assert "-e builtin:codemode" in scout_args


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
    assert "-e builtin:codemode" in args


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
    assert "-e builtin:codemode" in args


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
    assert "-e builtin:codemode" in args
    assert "web_search" not in args
    assert "fetch_content" not in args
    assert "-e /" not in args


def test_spawn_advisor_codex_refused(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    refused = hd_env.hd("spawn", "adv", "advisor", "--agent", "codex", "--model", "gpt-x")
    assert refused.returncode == 1
    assert "scout, reviewer or worker only" in refused.output


def test_spawn_missing_cwd(hd_env: HdEnv) -> None:
    """run_case spawn_missing_cwd (test_spawn.sh)."""
    missing = hd_env.repo / "missing"
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(missing), timeout=30)
    assert result.returncode == 1
    assert "no such directory" in result.output


def test_spawn_md5_fallback(hd_env: HdEnv) -> None:
    """run_case spawn_md5_fallback (test_spawn.sh).

    #25 replaced the fabricated digest with a real md5 of the pane id, so this
    case pins ``w1-<md5("test:p0")[:4]>`` instead of the obsolete tag.
    """
    narrow = hd_env.root / "narrow-bin"
    narrow.mkdir()
    for name in ("git", "ps", "python3"):
        located = shutil.which(name, path=hd_env.env["PATH"])
        assert located is not None, name
        (narrow / name).symlink_to(located)
    path = os.pathsep.join([str(narrow), str(Path(__file__).resolve().parent / "pyfake")])
    assert shutil.which("md5sum", path=path) is None
    assert shutil.which("md5", path=path) is None
    result = hd_env.hd("spawn", "w1", "worker", env={"PATH": path})
    assert result.returncode == 0, result.output
    assert (hd_env.fake / "agents" / "w1-379c").is_dir()
    assert (hd_env.fake / "agents" / target("w1")).is_dir()


def test_spawn_codex_roles(hd_env: HdEnv) -> None:
    """run_case spawn_codex_roles (test_spawn.sh)."""
    scout = hd_env.hd(
        "spawn", "sc", "scout", "--agent", "codex", "--model", "gpt-x", "--thinking", "low"
    )
    assert scout.returncode == 0, scout.output
    scout_args = hd_env.start_args("sc")
    assert "--kind codex" in scout_args
    assert "-s workspace-write" in scout_args
    assert 'model_reasoning_effort="low"' in scout_args

    worker = hd_env.hd("spawn", "w1", "worker", "--agent", "codex", "--model", "gpt-x")
    assert worker.returncode == 0, worker.output
    worker_args = hd_env.start_args("w1")
    assert "-s danger-full-access" in worker_args
    assert "workspace-write" not in worker_args
    assert "# Role: worker" in worker_args

    refused = hd_env.hd("spawn", "sk", "sidekick", "--agent", "codex")
    assert refused.returncode == 1
    assert "scout, reviewer or worker only" in refused.output


def test_spawn_codex_reviewer(hd_env: HdEnv) -> None:
    """run_case spawn_codex_reviewer (test_spawn.sh)."""
    reviewer = hd_env.hd("spawn", "rv", "reviewer", "--agent", "codex", "--model", "gpt-x")
    assert reviewer.returncode == 0, reviewer.output
    reviewer_args = hd_env.start_args("rv")
    assert "--kind codex" in reviewer_args
    assert "-s workspace-write" in reviewer_args

    refused = hd_env.hd("spawn", "sk", "sidekick", "--agent", "codex", "--model", "gpt-x")
    assert refused.returncode == 1
    assert "scout, reviewer or worker only" in refused.output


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


def add_worktree(env: HdEnv, name: str) -> str:
    added = env.git("worktree", "add", "-q", str(env.root / name), "-b", name)
    assert added.returncode == 0, added.stderr
    top = env.git("rev-parse", "--show-toplevel", cwd=env.root / name)
    assert top.returncode == 0, top.stderr
    return top.stdout.strip()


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


def test_worktree_unmanaged_spawn_has_only_worker_env(hd_env: HdEnv) -> None:
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(hd_env.repo))
    assert result.returncode == 0, result.output
    call = hd_env.calls_matching("tab", "create")[-1]
    assert [call[i + 1] for i, value in enumerate(call) if value == "--env"] == ["HD_WORKER=1"]
    assert json.loads((hd_env.fake / "panes" / "p1" / "env.json").read_text()) == {"HD_WORKER": "1"}


def test_spawn_installed_agent_state_extension_still_loaded(hd_env: HdEnv) -> None:
    agent_dir = Path(hd_env.env["PI_CODING_AGENT_DIR"])
    extension = agent_dir / "extensions" / "herdr-agent-state.ts"
    extension.parent.mkdir(parents=True)
    extension.write_text("// installed state hook\n", encoding="utf-8")
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", str(hd_env.repo))
    assert result.returncode == 0, result.output
    assert f"-e {extension}" in hd_env.start_args("w1")
    call = hd_env.calls_matching("tab", "create")[-1]
    assert [call[i + 1] for i, value in enumerate(call) if value == "--env"] == ["HD_WORKER=1"]


def test_worktree_fake_records_env_options(hd_env: HdEnv) -> None:
    tab = hd_env.herdr("tab", "create", "--workspace", "w1", "--env", "A=1", "--env", "B=2")
    assert tab.returncode == 0, tab.stderr
    split = hd_env.herdr("pane", "split", "--pane", "p1", "--env", "A=1", "--env", "B=2")
    assert split.returncode == 0, split.stderr
    for pane in ("p1", "p2"):
        assert json.loads((hd_env.fake / "panes" / pane / "env.json").read_text()) == {
            "A": "1",
            "B": "2",
        }


def test_worktree_symlink_workspace_placement(hd_env: HdEnv) -> None:
    worktree = add_worktree(hd_env, "wt")
    link = hd_env.root / "alias"
    link.symlink_to(worktree, target_is_directory=True)
    (hd_env.fake / "workspaces.json").write_text(
        json.dumps(
            {
                "result": {
                    "workspaces": [{"workspace_id": "w2", "worktree": {"checkout_path": str(link)}}]
                }
            }
        )
    )
    result = hd_env.hd("spawn", "w1", "worker", "--cwd", worktree)
    assert result.returncode == 0, result.output
    assert tab_workspaces(hd_env) == ["w2"]


def test_place_agent_in_worktree_workspace(hd_env: HdEnv) -> None:
    """run_case place_agent_in_worktree_workspace (test_place.sh)."""
    main = hd_env.git("rev-parse", "--show-toplevel")
    assert main.returncode == 0, main.stderr
    worktree = add_worktree(hd_env, "wt")
    (hd_env.fake / "workspaces.json").write_text(
        json.dumps(
            {
                "result": {
                    "workspaces": [
                        {"workspace_id": "w1", "worktree": {"checkout_path": main.stdout.strip()}},
                        {"workspace_id": "w2", "worktree": {"checkout_path": worktree}},
                    ]
                }
            }
        ),
        encoding="utf-8",
    )

    first = hd_env.hd("spawn", "a", "worker", "--cwd", worktree)
    assert first.returncode == 0, first.output
    second = hd_env.hd("spawn", "b", "worker")
    assert second.returncode == 0, second.output
    workspaces = tab_workspaces(hd_env)
    assert "w2" in workspaces, workspaces
    assert "w1" in workspaces, workspaces


def test_place_unknown_worktree_in_lead_workspace(hd_env: HdEnv) -> None:
    """run_case place_unknown_worktree_in_lead_workspace (test_place.sh)."""
    worktree = add_worktree(hd_env, "loose")
    (hd_env.fake / "workspaces.json").write_text(
        json.dumps(
            {
                "result": {
                    "workspaces": [
                        {"workspace_id": "w9", "worktree": {"checkout_path": "/elsewhere"}}
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    result = hd_env.hd("spawn", "a", "worker", "--cwd", worktree)
    assert result.returncode == 0, result.output
    assert tab_workspaces(hd_env) == ["w1"]


def test_place_two_by_two_grid(hd_env: HdEnv) -> None:
    """run_case place_two_by_two_grid (test_place.sh)."""
    for number in range(1, 6):
        spawned = hd_env.hd("spawn", f"a{number}", "worker")
        assert spawned.returncode == 0, spawned.output
    splits = normalized_calls(hd_env, "pane", "split", drop=("--cwd", "--env"))
    assert splits == [
        ["--pane", "p1", "--direction", "right"],
        ["--pane", "p1", "--direction", "down"],
        ["--pane", "p2", "--direction", "down"],
    ]
    assert len(hd_env.calls_matching("tab", "create")) == 2
    assert (hd_env.fake / "tabs" / "w1:t2").read_text(encoding="utf-8").strip() == "p5"


def test_place_reuses_freed_slot(hd_env: HdEnv) -> None:
    """run_case place_reuses_freed_slot (test_place.sh)."""
    for number in range(1, 5):
        spawned = hd_env.hd("spawn", f"a{number}", "worker")
        assert spawned.returncode == 0, spawned.output
    closed = hd_env.herdr("pane", "close", "p3")
    assert closed.returncode == 0, closed.stderr
    refilled = hd_env.hd("spawn", "a5", "worker")
    assert refilled.returncode == 0, refilled.output
    assert len(hd_env.calls_matching("tab", "create")) == 1
    last = normalized_calls(hd_env, "pane", "split", drop=("--cwd", "--env"))[-1]
    assert last == ["--pane", "p1", "--direction", "down"]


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


def test_friction_and_rejected_documentation() -> None:
    delegate = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert 'hd friction "<what got in the way>"' in delegate
    assert 'event: "rejected"' in delegate
    assert "without an agent name" in delegate


# --- fake CLI contract -----------------------------------------------------


def test_pyfake_clis_are_stdlib_python_shims() -> None:
    """The fakes are executable python3 shims with no external JSON tooling."""
    for name in ("herdr", "pi"):
        path = SKILL / "tests" / "pyfake" / name
        first_line = path.read_text(encoding="utf-8").splitlines()[0]
        assert first_line == "#!/usr/bin/env python3", name
        assert os.access(path, os.X_OK), name


def test_pyfake_herdr_logs_every_call(hd_env: HdEnv) -> None:
    """calls.log holds tab-separated argv with newlines escaped."""
    result = hd_env.herdr("pane", "process-info", "--pane", "p1")
    assert result.returncode == 0, result.stderr
    hd_env.herdr("agent", "read", "line\nbreak")
    calls = hd_env.calls()
    assert calls[0] == ["pane", "process-info", "--pane", "p1"]
    assert calls[1] == ["agent", "read", "line\\nbreak"]
    assert (hd_env.fake / "calls.log").read_text(encoding="utf-8").splitlines()[0] == (
        "pane\tprocess-info\t--pane\tp1"
    )


def test_pyfake_agent_start_get_and_errors(hd_env: HdEnv) -> None:
    """agent start writes the session record; agent get reports it."""
    started = hd_env.herdr(
        "agent",
        "start",
        target("w1"),
        "--kind",
        "pi",
        "--pane",
        "p1",
        "--timeout",
        "60000",
        "--",
        "pi",
        "--model",
        "prov/m1",
    )
    assert started.returncode == 0, started.stderr
    directory = hd_env.fake / "agents" / target("w1")
    assert (directory / "status").read_text(encoding="utf-8") == "idle"
    assert (directory / "session.jsonl").read_text(encoding="utf-8") == ""
    assert (directory / "start.args").read_text(encoding="utf-8") == (
        f"agent start {target('w1')} --kind pi --pane p1 --timeout 60000 -- pi --model prov/m1\n"
    )

    got = hd_env.herdr("agent", "get", target("w1"))
    assert got.returncode == 0, got.stderr
    agent = json.loads(got.stdout)["result"]["agent"]
    assert agent["agent"] == "pi"
    assert agent["agent_status"] == "idle"
    assert agent["pane_id"] == "p1"
    assert agent["tab_id"] == "t1"
    assert agent["agent_session"]["value"] == str(directory / "session.jsonl")

    missing = hd_env.herdr("agent", "get", "nosuch")
    assert missing.returncode == 1
    assert json.loads(missing.stderr)["error"]["code"] == "agent_not_found"

    reported = hd_env.herdr(
        "pane", "report-agent", "--source", "cli", "--agent", "pi", "--state", "busy", "p2"
    )
    assert reported.returncode == 0, reported.stderr
    pane_agent = hd_env.herdr("agent", "get", "p2")
    assert pane_agent.returncode == 0, pane_agent.stderr
    payload = json.loads(pane_agent.stdout)["result"]["agent"]
    assert payload["pane_id"] == "p2"
    assert payload["tab_id"] == "w1:t1"
    assert payload["agent_status"] == "busy"
    assert payload["agent"] == "pi"


def test_pyfake_agent_get_runs_its_hook_and_ignores_its_status(hd_env: HdEnv) -> None:
    """on-agent-get sees the target; a non-zero hook exit still yields a result."""
    log = hd_env.fake / "hook.log"
    hd_env.write_hook("on-agent-get", f"printf '%s\\n' \"$*\" >> '{log}'\nexit 3\n")
    hd_env.herdr(
        "pane", "report-agent", "--source", "cli", "--agent", "pi", "--state", "idle", "p4"
    )
    result = hd_env.herdr("agent", "get", "p4")
    assert result.returncode == 0, result.stderr
    assert log.read_text(encoding="utf-8") == "p4\n"
    assert json.loads(result.stdout)["result"]["agent"]["pane_id"] == "p4"


def test_pyfake_agent_prompt_records_text_and_propagates_hook_status(hd_env: HdEnv) -> None:
    """agent prompt stores text/count, runs on-prompt, and returns its exit code."""
    hd_env.herdr("agent", "start", target("w1"), "--kind", "pi")
    directory = hd_env.fake / "agents" / target("w1")
    log = hd_env.fake / "hook.log"
    hd_env.write_hook("on-prompt", f"printf '%s\\n' \"$*\" >> '{log}'\nexit 7\n")

    first = hd_env.herdr(
        "agent", "prompt", target("w1"), "do the thing", "--wait", "--timeout", "5000"
    )
    assert first.returncode == 7
    assert (directory / "last-prompt").read_text(encoding="utf-8") == "do the thing"
    assert (directory / "last-prompt-args").read_text(encoding="utf-8") == "--wait --timeout 5000\n"
    assert (directory / "prompt-count").read_text(encoding="utf-8") == "1"
    assert log.read_text(encoding="utf-8") == (f"{target('w1')} {directory / 'session.jsonl'} 1\n")
    second = hd_env.herdr("agent", "prompt", target("w1"), "again")
    assert second.returncode == 7
    assert (directory / "prompt-count").read_text(encoding="utf-8") == "2"

    missing = hd_env.herdr("agent", "prompt", "nosuch", "hello")
    assert missing.returncode == 1
    assert json.loads(missing.stderr)["error"]["code"] == "agent_not_ready"


def test_pyfake_agent_wait_uses_its_hook(hd_env: HdEnv) -> None:
    """agent wait is a hook pass-through for the target."""
    quiet = hd_env.herdr("agent", "wait", target("w1"), "--timeout", "5000")
    assert quiet.returncode == 0
    log = hd_env.fake / "hook.log"
    hd_env.write_hook("on-wait", f"printf '%s\\n' \"$*\" >> '{log}'\nexit 5\n")
    waited = hd_env.herdr("agent", "wait", target("w1"))
    assert waited.returncode == 5
    assert log.read_text(encoding="utf-8") == f"{target('w1')}\n"


def test_pyfake_agent_read_returns_the_pane_screen(hd_env: HdEnv) -> None:
    """agent read falls back to the pane screen, then to SCREEN TAIL."""
    (hd_env.fake / "panes" / "p1").mkdir(parents=True)
    (hd_env.fake / "panes" / "p1" / "screen").write_text("visible text\n", encoding="utf-8")
    read = hd_env.herdr("agent", "read", "p1", "--source", "recent-unwrapped", "--lines", "40")
    assert read.returncode == 0, read.stderr
    assert read.stdout == "visible text\n"
    default = hd_env.herdr("agent", "read", "nosuch")
    assert default.stdout == "SCREEN TAIL\n"
    named = hd_env.herdr("agent", "start", target("w1"), "--kind", "pi")
    assert named.returncode == 0
    assert hd_env.herdr("agent", "read", target("w1")).stdout == "SCREEN TAIL\n"


def test_pyfake_agent_rename_writes_aliases(hd_env: HdEnv) -> None:
    """agent rename points an alias at the reported pane; get follows it."""
    hd_env.herdr(
        "pane", "report-agent", "--source", "cli", "--agent", "pi", "--state", "idle", "p2"
    )
    renamed = hd_env.herdr("agent", "rename", "p2", "alias")
    assert renamed.returncode == 0, renamed.stderr
    assert (hd_env.fake / "aliases" / "alias").read_text(encoding="utf-8") == "p2\n"
    assert (hd_env.fake / "panes" / "p2" / "alias").read_text(encoding="utf-8") == "alias\n"
    followed = hd_env.herdr("agent", "get", "alias")
    assert json.loads(followed.stdout)["result"]["agent"]["pane_id"] == "p2"


def test_pyfake_pane_get_and_process_info(hd_env: HdEnv) -> None:
    """pane get auto-creates p1 and reports the fake workspace identity."""
    got = hd_env.herdr("pane", "get", "p1")
    assert got.returncode == 0, got.stderr
    pane = json.loads(got.stdout)["result"]["pane"]
    assert pane == {"pane_id": "p1", "tab_id": "w1:t1", "workspace_id": "w1"}
    closed = hd_env.herdr("pane", "close", "p1")
    assert closed.returncode == 0
    gone = hd_env.herdr("pane", "get", "p1")
    assert gone.returncode == 1
    assert json.loads(gone.stderr)["error"]["code"] == "pane_not_found"

    info = hd_env.herdr("pane", "process-info", "--pane", "test:p0")
    assert info.returncode == 0, info.stderr
    assert json.loads(info.stdout)["result"]["process_info"]["shell_pid"] == os.getpid()
    (hd_env.fake / "panes" / "p9").mkdir(parents=True)
    (hd_env.fake / "panes" / "p9" / "shell-pid").write_text("4242\n", encoding="utf-8")
    override = hd_env.herdr("pane", "process-info", "--pane", "p9")
    assert json.loads(override.stdout)["result"]["process_info"] == {
        "pane_id": "p9",
        "shell_pid": 4242,
    }


def test_pyfake_pane_split_builds_the_two_by_two_grid(hd_env: HdEnv) -> None:
    """pane split allocates p<N>, halves the anchor rows and appends the tab."""
    created = hd_env.herdr(
        "tab", "create", "--workspace", "w1", "--cwd", "/tmp", "--label", "agents", "--no-focus"
    )
    assert created.returncode == 0, created.stderr
    right = hd_env.herdr(
        "pane", "split", "--pane", "p1", "--direction", "right", "--cwd", "/tmp", "--no-focus"
    )
    assert right.returncode == 0, right.stderr
    assert json.loads(right.stdout)["result"]["pane"] == {"pane_id": "p2", "tab_id": "w1:t1"}
    assert (hd_env.fake / "panes" / "p2" / "rows").read_text(encoding="utf-8") == "52"
    down = hd_env.herdr(
        "pane", "split", "--pane", "p1", "--direction", "down", "--cwd", "/tmp", "--no-focus"
    )
    assert json.loads(down.stdout)["result"]["pane"] == {"pane_id": "p3", "tab_id": "w1:t1"}
    assert (hd_env.fake / "panes" / "p1" / "rows").read_text(encoding="utf-8") == "26"
    assert (hd_env.fake / "panes" / "p3" / "rows").read_text(encoding="utf-8") == "26"
    assert (hd_env.fake / "panes" / "p3" / "below").read_text(encoding="utf-8") == "p1"
    assert (hd_env.fake / "tabs" / "w1:t1").read_text(encoding="utf-8").splitlines() == [
        "p1",
        "p2",
        "p3",
    ]


def test_pyfake_pane_list_reports_open_panes_with_rows(hd_env: HdEnv) -> None:
    """pane list carries tab ids and integer viewport rows, skipping closed panes."""
    empty = hd_env.herdr("pane", "list", "--workspace", "w1")
    assert empty.returncode == 0
    assert json.loads(empty.stdout) == {"result": {"panes": [{"pane_id": "p1", "tab_id": "w1:t1"}]}}

    hd_env.herdr("tab", "create", "--workspace", "w1", "--cwd", "/tmp", "--label", "a")
    hd_env.herdr("pane", "split", "--pane", "p1", "--direction", "down", "--cwd", "/tmp")
    listed = hd_env.herdr("pane", "list", "--workspace", "w1")
    panes = json.loads(listed.stdout)["result"]["panes"]
    assert [
        (pane["pane_id"], pane["tab_id"], pane["scroll"]["viewport_rows"]) for pane in panes
    ] == [
        ("p1", "w1:t1", 26),
        ("p2", "w1:t1", 26),
    ]
    hd_env.herdr("pane", "close", "p1")
    remaining = json.loads(hd_env.herdr("pane", "list", "--workspace", "w1").stdout)
    assert [pane["pane_id"] for pane in remaining["result"]["panes"]] == ["p2"]
    assert (hd_env.fake / "panes" / "p1").is_dir()


def test_pyfake_pane_read_returns_the_screen(hd_env: HdEnv) -> None:
    """pane read prints the stored screen, or SCREEN TAIL when absent."""
    assert hd_env.herdr("pane", "read", "p7").stdout == "SCREEN TAIL\n"
    (hd_env.fake / "panes" / "p7").mkdir(parents=True)
    (hd_env.fake / "panes" / "p7" / "screen").write_text("screen text\n", encoding="utf-8")
    read = hd_env.herdr("pane", "read", "p7", "--source", "visible")
    assert read.returncode == 0
    assert read.stdout == "screen text\n"


def test_pyfake_pane_run_and_wait_output(hd_env: HdEnv) -> None:
    """pane run records the command, arms ready, and honours both hooks."""
    run = hd_env.herdr("pane", "run", "p1", "echo hi")
    assert run.returncode == 0, run.stderr
    assert (hd_env.fake / "panes" / "p1" / "run").read_text(encoding="utf-8") == "echo hi"
    assert (hd_env.fake / "panes" / "p1" / "ready").is_file()
    waited = hd_env.herdr(
        "pane", "wait-output", "p1", "--match", "Type a prompt", "--timeout", "5000"
    )
    assert waited.returncode == 0
    wrong = hd_env.herdr("pane", "wait-output", "p1", "--match", "something else")
    assert wrong.returncode == 1
    missing = hd_env.herdr("pane", "wait-output", "p2", "--match", "Type a prompt")
    assert missing.returncode == 1

    (hd_env.fake / "panes" / "p3").mkdir(parents=True)
    (hd_env.fake / "panes" / "p3" / "fail-ready").touch()
    failed = hd_env.herdr("pane", "wait-output", "p3", "--match", "Type a prompt")
    assert failed.returncode == 1
    hd_env.herdr("pane", "run", "p3", "true")
    assert not (hd_env.fake / "panes" / "p3" / "ready").exists()

    log = hd_env.fake / "hook.log"
    hd_env.write_hook("on-pane-run", f"printf '%s\\n' \"$*\" >> '{log}'\nexit 9\n")
    hooked = hd_env.herdr("pane", "run", "p4", "make test")
    assert hooked.returncode == 9
    assert log.read_text(encoding="utf-8") == "p4 make test\n"
    assert not (hd_env.fake / "panes" / "p4" / "ready").exists()


def test_pyfake_pane_send_text_and_keys(hd_env: HdEnv) -> None:
    """send-text counts each line; send-keys runs on-enter and propagates its exit."""
    hd_env.herdr("pane", "send-text", "p1", "first")
    hd_env.herdr("pane", "send-text", "p1", "second")
    directory = hd_env.fake / "panes" / "p1"
    assert (directory / "send-count").read_text(encoding="utf-8") == "2"
    assert (directory / "send-text-1").read_text(encoding="utf-8") == "first"
    assert (directory / "send-text-2").read_text(encoding="utf-8") == "second"
    assert (directory / "send-text").read_text(encoding="utf-8") == "second"

    keys = hd_env.herdr("pane", "send-keys", "p1", "enter")
    assert keys.returncode == 0
    assert (directory / "send-keys").read_text(encoding="utf-8") == "enter\n"

    log = hd_env.fake / "hook.log"
    hd_env.write_hook("on-enter", f"printf '%s\\n' \"$*\" >> '{log}'\nexit 8\n")
    hooked = hd_env.herdr("pane", "send-keys", "p2", "enter")
    assert hooked.returncode == 8
    assert log.read_text(encoding="utf-8") == "p2\n"


def test_pyfake_pane_report_and_release_agent(hd_env: HdEnv) -> None:
    """report-agent materialises pane state; release-agent hides it again."""
    reported = hd_env.herdr(
        "pane",
        "report-agent",
        "--source",
        "cli",
        "--agent",
        "pi",
        "--state",
        "working",
        "--agent-session-id",
        "sid",
        "--agent-session-path",
        "/tmp/session.jsonl",
        "p2",
    )
    assert reported.returncode == 0, reported.stderr
    directory = hd_env.fake / "panes" / "p2"
    assert (directory / "status").read_text(encoding="utf-8") == "working\n"
    assert (directory / "agent").read_text(encoding="utf-8") == "pi\n"
    assert (directory / "source").read_text(encoding="utf-8") == "cli\n"
    assert (directory / "session-id").read_text(encoding="utf-8") == "sid\n"
    assert (directory / "session-path").read_text(encoding="utf-8") == "/tmp/session.jsonl\n"
    assert json.loads((directory / "report.json").read_text(encoding="utf-8")) == {
        "source": "cli",
        "agent": "pi",
        "state": "working",
        "session_id": "sid",
        "session_path": "/tmp/session.jsonl",
    }
    assert (directory / "reported").is_file()
    assert hd_env.herdr("agent", "get", "p2").returncode == 0

    missing = hd_env.herdr(
        "pane", "report-agent", "--source", "cli", "--agent", "pi", "--state", "idle"
    )
    assert missing.returncode == 2
    missing_release = hd_env.herdr("pane", "release-agent", "--source", "cli", "--agent", "pi")
    assert missing_release.returncode == 2

    released = hd_env.herdr("pane", "release-agent", "--source", "cli", "--agent", "pi", "p2")
    assert released.returncode == 0, released.stderr
    assert (directory / "released").is_file()
    assert hd_env.herdr("agent", "get", "p2").returncode == 1
    assert hd_env.herdr("pane", "get", "p2").returncode == 0


def test_pyfake_pane_report_agent_session_records_ids(hd_env: HdEnv) -> None:
    """report-agent-session stores the session id/path without a report."""
    reported = hd_env.herdr(
        "pane",
        "report-agent-session",
        "--source",
        "cli",
        "--agent",
        "pi",
        "--agent-session-id",
        "sid2",
        "--agent-session-path",
        "/tmp/s2.jsonl",
        "--session-start-source",
        "hook",
        "--seq",
        "7",
        "p3",
    )
    assert reported.returncode == 0, reported.stderr
    directory = hd_env.fake / "panes" / "p3"
    assert (directory / "session-id").read_text(encoding="utf-8") == "sid2\n"
    assert (directory / "session-path").read_text(encoding="utf-8") == "/tmp/s2.jsonl\n"
    assert not (directory / "reported").exists()


def test_pyfake_tab_create_and_get(hd_env: HdEnv) -> None:
    """tab create numbers tabs per workspace and get reports the pane count."""
    first = hd_env.herdr(
        "tab", "create", "--workspace", "w1", "--cwd", "/tmp", "--label", "a", "--no-focus"
    )
    second = hd_env.herdr(
        "tab", "create", "--workspace", "w1", "--cwd", "/tmp", "--label", "b", "--no-focus"
    )
    other = hd_env.herdr(
        "tab", "create", "--workspace", "w2", "--cwd", "/tmp", "--label", "c", "--no-focus"
    )
    assert json.loads(first.stdout)["result"] == {
        "tab": {"tab_id": "w1:t1"},
        "root_pane": {"pane_id": "p1"},
    }
    assert json.loads(second.stdout)["result"] == {
        "tab": {"tab_id": "w1:t2"},
        "root_pane": {"pane_id": "p2"},
    }
    assert json.loads(other.stdout)["result"] == {
        "tab": {"tab_id": "w2:t1"},
        "root_pane": {"pane_id": "p3"},
    }
    assert (hd_env.fake / "tabs" / "w1:t1").read_text(encoding="utf-8") == "p1\n"
    assert (hd_env.fake / "tabs" / "w1:t2").read_text(encoding="utf-8") == "p2\n"
    assert (hd_env.fake / "tabs" / "w2:t1").read_text(encoding="utf-8") == "p3\n"
    got = hd_env.herdr("tab", "get", "w1:t1")
    assert got.returncode == 0
    assert json.loads(got.stdout) == {"result": {"tab": {"pane_count": 1}}}


def test_pyfake_workspace_list_reads_workspaces_json(hd_env: HdEnv) -> None:
    """workspace list echoes workspaces.json verbatim and stays empty without it."""
    empty = hd_env.herdr("workspace", "list")
    assert empty.returncode == 0
    assert empty.stdout == ""
    body = '{"result":{"workspaces":[{"workspace_id":"w1"}]}}'
    (hd_env.fake / "workspaces.json").write_text(body, encoding="utf-8")
    listed = hd_env.herdr("workspace", "list")
    assert listed.returncode == 0
    assert listed.stdout == body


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


@pytest.mark.parametrize("name", ["herdr", "pi"])
def test_pyfake_requires_fake_dir(hd_env: HdEnv, name: str) -> None:
    """Both fakes refuse to run without FAKE_DIR, like the Bash originals."""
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
    run: Run = hd_env.hd("ls", env={"HERDR_ENV": None})
    assert run.returncode == 1
    assert run.output.startswith("hd: ")
    assert "Traceback" not in run.output
