from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "journal_stats.py"


def _load_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("journal_stats", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["journal_stats"] = module
    spec.loader.exec_module(module)
    return module


MOD = _load_module()

FIXTURE_LINES = [
    json.dumps(
        {
            "event": "ask",
            "ts": "2026-11-09T10:00:00+05:00",
            "role": "worker",
            "model": "opencode-go/deepseek-v4.1-flash",
            "status": "STATUS: done",
            "autofix": 0,
            "scope": ["a"],
            "outside_scope": [],
        }
    ),
    json.dumps(
        {
            "event": "ask",
            "ts": "2026-11-20T10:00:00+05:00",
            "role": "worker",
            "model": "openai-codex/gpt-6.2-astra",
            "status": "СТАТУС: готово",
            "autofix": "1",
            "scope": ["a"],
            "outside_scope": ["b"],
        }
    ),
    json.dumps(
        {
            "event": "ask",
            "ts": "2026-11-21T10:00:00+05:00",
            "role": "reviewer",
            "model": "gpt-6.2-sol",
            "status": "STATUS: needs_decision",
            "autofix": None,
        }
    ),
    json.dumps(
        {
            "event": "ask",
            "ts": "2026-12-03T16:15:20+0500",
            "role": "scout",
            "model": "opencode-go/hy4-flash",
            "status": "СТАТУС: нужно решение",
        }
    ),
    json.dumps({"event": "note", "ts": "2026-12-04T10:00:00+05:00", "text": "ignored"}),
    json.dumps(
        {
            "event": "ask",
            "ts": "2026-11-15T10:00:00+05:00",
            "role": "sidekick",
            "model": "pi default",
            "status": "",
            "autofix": 0,
        }
    ),
]

EXPECTED_BLOCK = (
    "`hd` writes one line per task to a local journal. From 9 November to 3 December 2026:\n"
    "\n"
    "- **5** delegated tasks: 2 to workers, 1 to scouts, 1 to reviewers, "
    "1 to the sidekick, 0 to researchers, 0 to advisors.\n"
    "- **60%** ran on cheap models. Strong models ran the rest, including "
    "1 worker tasks, 1 reviews, and 0 advisor consults.\n"
    "- Tasks sent back at least once: **1** of 3 with auto-return data (33%). "
    "By role: worker 1. Causes: unknown 1.\n"
    "- Decision requests: **2**. By role: scout 1, reviewer 1.\n"
    "- In **1** of 2 tasks with a Scope, `hd` flagged files changed outside it. "
    "Some were my own parallel edits: `hd` sees what changed, not who changed it.\n"
)


def test_advisor_ask_counts_in_totals_and_strong_breakdown() -> None:
    records = [
        {
            "event": "ask",
            "ts": "2026-11-09T10:00:00+05:00",
            "role": "worker",
            "model": "gpt-6.2-sol",
        },
        {
            "event": "ask",
            "ts": "2026-11-10T10:00:00+05:00",
            "role": "advisor",
            "model": "openai-codex/gpt-6.2-astra",
            "status": "STATUS: done",
        },
    ]
    stats = MOD.summarize(records)
    assert stats.asks == 2
    assert stats.advisors == 1
    assert stats.strong_advisors == 1
    block = MOD.render(stats)
    assert (
        "- **2** delegated tasks: 1 to workers, 0 to scouts, 0 to reviewers, "
        "0 to the sidekick, 0 to researchers, 1 to advisors." in block
    )
    assert (
        "Strong models ran the rest, including 1 worker tasks, 0 reviews, "
        "and 1 advisor consults." in block
    )


def test_designer_and_ui_critic_count_separately() -> None:
    records = [
        {
            "event": "ask",
            "ts": "2026-11-09T10:00:00+05:00",
            "role": "designer",
            "model": "openai-codex/gpt-6.2-astra",
            "status": "STATUS: done",
        },
        {
            "event": "ask",
            "ts": "2026-11-10T10:00:00+05:00",
            "role": "ui-critic",
            "model": "openai-codex/gpt-6.2-astra",
            "status": "STATUS: done",
        },
    ]
    stats = MOD.summarize(records)
    assert stats.designers == 1
    assert stats.ui_critics == 1
    assert stats.strong_designers == 1
    assert stats.strong_ui_critics == 1
    assert stats.workers == 0
    assert stats.reviewers == 0
    block = MOD.render(stats)
    assert "1 to designers" in block
    assert "1 to ui-critics" in block


def test_render_ui_roles_use_agent_label() -> None:
    records = [
        {"event": "ask", "role": "designer", "autofix": 1},
        {
            "event": "ask",
            "role": "ui-critic",
            "status": "STATUS: needs_decision",
            "autofix": 0,
        },
    ]
    block = MOD.render(MOD.summarize(records))
    lines = block.splitlines()
    autofix_line = next(line for line in lines if line.startswith("- Tasks sent back"))
    decision_line = next(line for line in lines if line.startswith("- Decision requests"))
    assert "By role: designer 1." in autofix_line
    assert "Causes: unknown 1." in autofix_line
    assert "By role: ui-critic 1." in decision_line
    assert "a worker said" not in block
    assert "a worker stopped" not in block


def test_autofix_and_decision_counts_are_tasks_by_role() -> None:
    records = [
        {
            "event": "ask",
            "role": "worker",
            "autofix": 2,
            "autofix_reasons": ["check"],
        },
        {
            "event": "ask",
            "role": "scout",
            "status": "STATUS: needs_decision",
            "autofix": 1,
            "autofix_reasons": ["claims"],
        },
    ]
    block = MOD.render(MOD.summarize(records))
    lines = block.splitlines()
    autofix_line = next(line for line in lines if line.startswith("- Tasks sent back"))
    decision_line = next(line for line in lines if line.startswith("- Decision requests"))
    assert "**2** of 2 with auto-return data (100%)" in autofix_line
    assert "By role: worker 1, scout 1." in autofix_line
    assert "Causes: check 1, claims 1." in autofix_line
    assert "(a task can have more than one cause)" not in autofix_line
    assert "- Decision requests: **1**." in decision_line
    assert "By role: scout 1." in decision_line
    assert "worker" not in decision_line
    assert "a worker said" not in block


def test_autofix_causes_count_tasks_and_legacy_as_unknown() -> None:
    records = [
        {
            "event": "ask",
            "role": "worker",
            "autofix": 1,
            "autofix_reasons": ["check", "scope", "check"],
        },
        {"event": "ask", "role": "worker", "autofix": 1},
    ]
    block = MOD.render(MOD.summarize(records))
    autofix_line = next(line for line in block.splitlines() if line.startswith("- Tasks sent back"))
    assert "**2** of 2 with auto-return data (100%)" in autofix_line
    assert "Causes: check 1, scope 1, unknown 1" in autofix_line
    assert "(a task can have more than one cause)" in autofix_line


def test_unknown_role_and_cause_labels_are_not_copied() -> None:
    records = [
        {
            "event": "ask",
            "role": "evil-role",
            "autofix": 1,
            "autofix_reasons": ["evil-cause", "check"],
        }
    ]
    block = MOD.render(MOD.summarize(records))
    assert "evil" not in block
    autofix_line = next(line for line in block.splitlines() if line.startswith("- Tasks sent back"))
    assert "By role: other 1." in autofix_line
    assert "Causes: check 1, unknown 1" in autofix_line


def test_render_fixture(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(FIXTURE_LINES) + "\n", encoding="utf-8")
    rc = MOD.main(["--journal", str(journal)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == EXPECTED_BLOCK
    assert captured.err == ""


def test_render_cross_year_dates() -> None:
    records = [
        {"event": "ask", "ts": "2026-12-30T10:00:00+05:00", "role": "worker"},
        {"event": "ask", "ts": "2027-01-02T10:00:00+05:00", "role": "worker"},
    ]
    out = MOD.render(MOD.summarize(records))
    first_line = out.splitlines()[0]
    assert first_line.endswith("From 30 December 2026 to 2 January 2027:")


def test_replace_block_in_readme(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(FIXTURE_LINES) + "\n", encoding="utf-8")
    readme = tmp_path / "README.md"
    readme.write_text(
        "# T\n\nintro\n<!-- journal-stats:start -->\nold\n<!-- journal-stats:end -->\ntail\n",
        encoding="utf-8",
    )
    rc = MOD.main(["--journal", str(journal), "--readme", str(readme)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert readme.read_text(encoding="utf-8") == (
        "# T\n\nintro\n<!-- journal-stats:start -->\n"
        + EXPECTED_BLOCK
        + "<!-- journal-stats:end -->\ntail\n"
    )


def test_missing_markers_exits_2_without_changing_readme(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(FIXTURE_LINES) + "\n", encoding="utf-8")
    readme = tmp_path / "README.md"
    readme.write_text("# T\nno markers\n", encoding="utf-8")
    rc = MOD.main(["--journal", str(journal), "--readme", str(readme)])
    assert rc == 2
    assert readme.read_text(encoding="utf-8") == "# T\nno markers\n"
    assert capsys.readouterr().err != ""


V2_FIXTURE_LINES = [
    json.dumps(
        {
            "event": "ask",
            "v": 2,
            "ts": "2026-11-09T10:00:00+05:00",
            "role": "scout",
            "model": "gpt-6.3-astra",
            "status": "STATUS: done",
            "final_outcome": "ok",
        }
    ),
    json.dumps(
        {
            "event": "ask",
            "v": 2,
            "ts": "2026-11-10T10:00:00+05:00",
            "role": "researcher",
            "model": "claude-sonnet",
            "status": "STATUS: done",
            "final_outcome": "ok",
        }
    ),
    json.dumps(
        {
            "event": "ask",
            "v": 2,
            "ts": "2026-11-11T10:00:00+05:00",
            "role": "worker",
            "model": "cheap/fast-1",
            "status": "STATUS: done",
            "final_outcome": "ok",
            "tokens": {"input": 100, "output": 20},
            "cost_usd": 0.001,
            "autofix_history": [{"cause": "check"}],
            "gate_timings": {"check": 1.2},
        }
    ),
    json.dumps(
        {
            "event": "ask",
            "v": 2,
            "ts": "2026-11-12T10:00:00+05:00",
            "role": "worker",
            "model": "cheap/fast-1",
            "status": "STATUS: provider_error",
            "final_outcome": "provider_error",
            "tokens": {"input": 10},
            "cost_usd": 0.0,
        }
    ),
    json.dumps(
        {
            "event": "friction",
            "v": 2,
            "ts": "2026-11-13T10:00:00+05:00",
            "name": "w1",
            "kind": "gate",
            "text": "slow gate",
        }
    ),
]


def test_v2_fixture_strong_other_and_no_skipped_lines(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    records = [json.loads(line) for line in V2_FIXTURE_LINES]
    stats = MOD.summarize(records)
    assert stats.asks == 4
    assert stats.strong_other == 2
    assert stats.cheap == 2
    assert (
        stats.cheap
        + stats.strong_workers
        + stats.strong_reviewers
        + stats.strong_advisors
        + stats.strong_designers
        + stats.strong_ui_critics
        + stats.strong_other
        == 4
    )
    assert "2 other tasks" in MOD.render(stats)
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join(V2_FIXTURE_LINES) + "\n", encoding="utf-8")
    rc = MOD.main(["--journal", str(journal)])
    assert rc == 0
    captured = capsys.readouterr()
    assert "2 other tasks" in captured.out
    assert "skipped" not in captured.err


def test_strong_sidekick_and_other_roles_count_as_strong_other() -> None:
    records = [
        {"event": "ask", "role": "sidekick", "model": "gpt-6.3-astra"},
        {"event": "ask", "role": "other", "model": "claude-sonnet"},
        {"event": "ask", "role": "mystery-role", "model": "opus-1"},
    ]
    stats = MOD.summarize(records)
    assert stats.asks == 3
    assert stats.strong_other == 3
    assert stats.cheap == 0
    assert "3 other tasks" in MOD.render(stats)


def test_invalid_json_line_skipped_and_reported(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    journal = tmp_path / "journal.jsonl"
    journal.write_text("\n".join([*FIXTURE_LINES, "not json"]) + "\n", encoding="utf-8")
    rc = MOD.main(["--journal", str(journal)])
    assert rc == 0
    captured = capsys.readouterr()
    assert captured.out == EXPECTED_BLOCK
    assert "journal_stats: skipped 1 invalid lines" in captured.err
