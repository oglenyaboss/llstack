"""Subprocess-level ports of the ask, gate, error and batch-wait Bash cases.

Every test drives the real ``hd`` executable through ``tests/conftest.py`` with
the Python fake ``herdr``/``pi`` CLIs and Python hook scripts. The docstring of
each test names the legacy ``run_case`` it replaces:

* ``test_ask.sh``: 79 cases (ask, Check/Scope/red/claims/autofix/exclusivity,
  fallback, admission, journal and docs contracts), names preserved
* ``test_brief_gate.sh``: 25 cases, names preserved
* ``test_review_gate.sh``: the 11 skill-local cases, names preserved
* ``test_errors.sh``: 19 cases, names preserved
* ``test_wait_batch.sh``: 8 cases, names preserved

``test_e2e_zcode.py`` carries the 41 ZCode cases; the cross-skill
``issue-ready`` template case lives in ``tests/test_cross_skill.py``.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from conftest import HdEnv, Run, wait_for

SKILL = Path(__file__).resolve().parents[1]


def spawn(env: HdEnv, name: str, role: str = "worker", *extra: str) -> Run:
    result = env.hd("spawn", name, role, *extra)
    assert result.returncode == 0, result.output
    assert env.calls()
    return result


def ask(env: HdEnv, name: str, brief: str, *extra: str) -> Run:
    result = env.hd("ask", name, brief, *extra)
    assert result.returncode == 0, result.output
    return result


def done_hook(env: HdEnv, text: str = "did it\nSTATUS: done", *, payload: bool = True) -> None:
    body = (
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        + ("write_payload(target)\n" if payload else "")
        + f"turn(session, {text!r})\n"
    )
    env.hook("on-prompt", body)


def state(env: HdEnv, name: str) -> Path:
    return env.state_file(name)


def no_state(env: HdEnv, name: str) -> None:
    assert not env.has_state(name), f"unexpected state file {name}"


def commit(env: HdEnv, *paths: str, message: str = "commit") -> None:
    if paths:
        added = env.git("add", *paths)
        assert added.returncode == 0, added.stderr
    result = env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        message,
    )
    assert result.returncode == 0, result.stderr


def empty_commit(env: HdEnv, message: str) -> None:
    result = env.git(
        "-c",
        "user.name=test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        message,
    )
    assert result.returncode == 0, result.stderr


def journal_entry(env: HdEnv, name: str = "") -> dict[str, object]:
    entries = [
        entry for entry in env.journal_entries("ask") if not name or entry.get("name") == name
    ]
    assert entries, f"no ask journal entry for {name}"
    return entries[-1]


def claims_hook(env: HdEnv, first: str, next_text: str | None = None) -> None:
    env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        f"first = {first!r}\n"
        f"next_text = {next_text!r}\n"
        "if attempt == 1:\n"
        "    path = payload_path(target)\n"
        '    record = Path(os.environ["FAKE_DIR"]) / f"{target}.payload"\n'
        '    record.write_text(path + "\\n", encoding="utf-8")\n'
        '    Path(path).write_text(first + "\\n", encoding="utf-8")\n'
        "elif next_text is not None:\n"
        '    stored = Path(os.environ["FAKE_DIR"]) / f"{target}.payload"\n'
        '    Path(stored.read_text(encoding="utf-8").strip()).write_text(\n'
        '        next_text + "\\n", encoding="utf-8"\n'
        "    )\n"
        'turn(session, "STATUS: done")\n',
    )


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


def setup_claims(env: HdEnv, first: str, next_text: str | None = None, role: str = "scout") -> None:
    (env.repo / "src" / "a.txt").write_text(
        "".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8"
    )
    spawn(env, "w1", role)
    claims_hook(env, first, next_text)


def red_hook(
    env: HdEnv,
    *,
    impl: bool = True,
    extra: bool = False,
    first_pass: bool = False,
    test_only: bool = False,
    status: str = "done",
) -> None:
    body = [
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])",
        'Path("tests").mkdir(exist_ok=True)',
    ]
    if impl and not test_only:
        body += [
            'Path("src").mkdir(exist_ok=True)',
            'Path("src/impl.txt").write_text("hello\\n", encoding="utf-8")',
        ]
    if extra:
        body += [
            'Path("e2e").mkdir(exist_ok=True)',
            'Path("docs").mkdir(exist_ok=True)',
            'Path("e2e/flow.e2e-spec.ts").write_text("spec\\n", encoding="utf-8")',
            'Path("docs/notes.md").write_text("notes\\n", encoding="utf-8")',
        ]
    if first_pass:
        body += [
            "if attempt == 1:",
            '    Path("tests/check.sh").write_text("true\\n", encoding="utf-8")',
            "else:",
            '    Path("tests/check.sh").write_text('
            '"grep -q hello src/impl.txt\\n", encoding="utf-8")',
        ]
    elif test_only:
        body.append('Path("tests/check.sh").write_text("true\\n", encoding="utf-8")')
    else:
        body.append(
            'Path("tests/check.sh").write_text("grep -q hello src/impl.txt\\n", encoding="utf-8")'
        )
    body.append(f'turn(session, "STATUS: {status}")')
    env.hook("on-prompt", "\n".join(body) + "\n")


def ask_red(env: HdEnv, suffix: str = "") -> Run:
    result = env.hd("ask", "w1", "Do the work.\n\nCheck: `bash tests/check.sh`" + suffix)
    assert result.returncode == 0, result.output
    return result


def assert_after_line(text: str, first: str, second: str, label: str) -> None:
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line == first:
            assert index + 1 < len(lines), f"{label}: no line after {first!r}"
            assert lines[index + 1] == second, (
                f"{label}: line after {first!r} is {lines[index + 1]!r}, expected {second!r}"
            )
            return
    raise AssertionError(f"{label}: missing line {first!r} in:\n{text}")


# --- test_ask.sh -----------------------------------------------------------


def test_ask_codex_hook_review(hd_env: HdEnv) -> None:
    """run_case ask_codex_hook_review (test_ask.sh)."""
    result = hd_env.hd("spawn", "sc", "scout", "--agent", "codex")
    assert result.returncode == 0, result.output
    pane = hd_env.fake / "panes" / "p1"
    pane.mkdir(parents=True, exist_ok=True)
    (pane / "screen").write_text(
        "⚠ 1 hook needs review before it can run.\n  t trust all · enter review · esc close\n",
        encoding="utf-8",
    )
    reviewed = hd_env.hd("ask", "sc", "Read the code.")
    assert reviewed.returncode == 0, reviewed.output
    assert "STATUS: blocked_ui" in reviewed.output
    assert "hook needs review" in reviewed.output
    assert "t trust all · enter review · esc close" in reviewed.output
    assert hd_env.prompt_calls() == 0
    assert not (hd_env.run_root / "journal.jsonl").exists()


def test_ask_codex_folder_trust(hd_env: HdEnv) -> None:
    """run_case ask_codex_folder_trust (test_ask.sh)."""
    result = hd_env.hd("spawn", "sc", "scout", "--agent", "codex")
    assert result.returncode == 0, result.output
    pane = hd_env.fake / "panes" / "p1"
    pane.mkdir(parents=True, exist_ok=True)
    (pane / "screen").write_text("Trust this folder?\n", encoding="utf-8")
    blocked = hd_env.hd("ask", "sc", "Read the code.")
    assert "STATUS: blocked_ui" in blocked.output
    assert "Trust this folder?" in blocked.output
    assert hd_env.prompt_calls() == 0


def test_ask_pi_ignores_folder_trust(hd_env: HdEnv) -> None:
    """run_case ask_pi_ignores_folder_trust (test_ask.sh)."""
    result = hd_env.hd("spawn", "w1", "worker", "--agent", "pi")
    assert result.returncode == 0, result.output
    pane = hd_env.fake / "panes" / "p1"
    pane.mkdir(parents=True, exist_ok=True)
    (pane / "screen").write_text("Trust this folder?\n", encoding="utf-8")
    done_hook(hd_env)
    answered = ask(hd_env, "w1", "Do the work.")
    assert "blocked_ui" not in answered.output
    assert "STATUS: done" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_check_pipefail(hd_env: HdEnv) -> None:
    """run_case ask_check_pipefail (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env, "need a decision\nSTATUS: needs_decision")
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `false | cat`")
    assert "exit=1" in answered.output
    assert hd_env.prompt_calls() == 1
    assert "--- autofix" not in answered.output


def test_ask_autofix_check_fixed(hd_env: HdEnv) -> None:
    """run_case ask_autofix_check_fixed (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 1:\n"
        "    turn(session, 'first try\\nSTATUS: done')\n"
        "else:\n"
        "    Path('src').mkdir(exist_ok=True)\n"
        "    Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`")
    assert "--- autofix 1/2: check exit=1" in answered.output
    assert "fixed" in answered.output
    assert "exit=0" in answered.output
    assert "first try" not in answered.output
    assert hd_env.prompt_calls() == 2
    prompt = hd_env.agent_prompt_text()
    assert "Check `test -f src/b.txt` exited 1" in prompt
    assert "OUTPUT_FILE" in prompt


def test_ask_autofix_cap(hd_env: HdEnv) -> None:
    """run_case ask_autofix_cap (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env, "still broken\nSTATUS: done")
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`")
    assert hd_env.prompt_calls() == 3
    assert "--- autofix 2/2: check exit=1" in answered.output
    assert "exit=1" in answered.output
    assert "--- autofix 3" not in answered.output


def test_ask_autofix_russian_status(hd_env: HdEnv) -> None:
    """run_case ask_autofix_russian_status (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 1:\n"
        "    turn(session, 'не вышло\\nСТАТУС: готово')\n"
        "else:\n"
        "    Path('src').mkdir(exist_ok=True)\n"
        "    Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "    turn(session, 'исправил\\nСТАТУС: готово')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`")
    assert hd_env.prompt_calls() == 2
    assert "exit=0" in answered.output


def test_ask_autofix_scope_outside(hd_env: HdEnv) -> None:
    """run_case ask_autofix_scope_outside (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 1:\n"
        "    Path('src').mkdir(exist_ok=True)\n"
        "    Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "    Path('other.txt').write_text('other\\n', encoding='utf-8')\n"
        "else:\n"
        "    Path('other.txt').unlink(missing_ok=True)\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nScope: `src/b.txt`")
    assert "--- autofix 1/2: outside Scope: other.txt" in answered.output
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert "other.txt" in hd_env.agent_prompt_text()
    assert journal_entry(hd_env)["autofix_reasons"] == ["scope"]


def test_ask_autofix_journal(hd_env: HdEnv) -> None:
    """run_case ask_autofix_journal (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 1:\n"
        "    turn(session, 'first try\\nSTATUS: done')\n"
        "else:\n"
        "    Path('src').mkdir(exist_ok=True)\n"
        "    Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`")
    journal = hd_env.run_root / "journal.jsonl"
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 1
    entry = journal_entry(hd_env)
    assert entry["autofix"] == 1
    assert entry["autofix_reasons"] == ["check"]
    head = hd_env.git("rev-parse", "HEAD").stdout.strip()
    assert entry["head"] == head
    assert str(entry["base"])
    done_hook(hd_env)
    ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`")
    assert journal_entry(hd_env)["autofix"] == 0
    assert journal_entry(hd_env)["autofix_reasons"] == []


def test_ask_no_autofix_failed_status(hd_env: HdEnv) -> None:
    """run_case ask_no_autofix_failed_status (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env, "broken\nSTATUS: failed")
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`")
    assert hd_env.prompt_calls() == 1
    assert "--- autofix" not in answered.output


def test_ask_reply_check_scope(hd_env: HdEnv) -> None:
    """run_case ask_reply_check_scope (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/b.txt`\nScope: `src/b.txt`")
    assert "did it" in answered.output
    assert "ctx=3k" in answered.output
    assert "--- check: test -f src/b.txt" in answered.output
    assert "exit=0" in answered.output
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert hd_env.calls()


def test_ask_scope_outside_file(hd_env: HdEnv) -> None:
    """run_case ask_scope_outside_file (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "Path('other.txt').write_text('other\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nScope: `src/b.txt`")
    assert "--- scope: 2 changed, 1 outside Scope" in answered.output
    assert_after_line(
        answered.output, "--- scope: 2 changed, 1 outside Scope", "other.txt", "scope"
    )


def test_ask_scope_directory_and_glob(hd_env: HdEnv) -> None:
    """run_case ask_scope_directory_and_glob (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src/x').mkdir(parents=True, exist_ok=True)\n"
        "Path('tests').mkdir(exist_ok=True)\n"
        "Path('src/x/y.txt').write_text('x\\n', encoding='utf-8')\n"
        "Path('tests/t.txt').write_text('t\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nScope: `src/` `tests/*.txt`")
    assert "--- scope: 2 changed, 0 outside Scope" in answered.output


def test_ask_journal_line(hd_env: HdEnv) -> None:
    """run_case ask_journal_line (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "Path('other.txt').write_text('other\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    brief = "Do the work.\n\nCheck: `test -f src/b.txt`\nScope: `src/b.txt`"
    ask(hd_env, "w1", brief)
    journal = hd_env.run_root / "journal.jsonl"
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 1
    entry = journal_entry(hd_env)
    assert entry["event"] == "ask"
    assert isinstance(entry["ts"], str)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}", entry["ts"])
    assert entry["status"] == "STATUS: done"
    assert entry["check_exit"] == "0"
    assert entry["outside_scope"] == ["other.txt"]
    brief_path = Path(str(entry["brief"]))
    payload_path = Path(str(entry["payload"]))
    assert brief_path.is_file()
    assert payload_path.is_file()
    assert brief_path.read_text(encoding="utf-8").rstrip("\n") == brief


def test_ask_result_ignores_non_object_session_lines(hd_env: HdEnv) -> None:
    """run_case ask_result_ignores_non_object_session_lines (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'did it\\nSTATUS: done')\n"
        "with open(session, 'a', encoding='utf-8') as handle:\n"
        "    handle.write('null\\n[]\\n\"note\"\\n42\\ntrue\\n\\n')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert answered.returncode == 0
    result = hd_env.hd("result", "w1")
    assert result.returncode == 0, result.output
    assert "did it" in result.output
    assert "STATUS: done" in result.output
    session = hd_env.single_agent_dir() / "session.jsonl"
    with session.open("a", encoding="utf-8") as handle:
        handle.write("{broken json\n")
    broken = hd_env.hd("result", "w1")
    assert broken.returncode != 0
    assert "invalid session entry" in broken.output
    assert "Traceback" not in broken.output


def test_ask_diff_ignores_pre_dirty_file(hd_env: HdEnv) -> None:
    """run_case ask_diff_ignores_pre_dirty_file (test_ask.sh)."""
    spawn(hd_env, "w1")
    with (hd_env.repo / "src" / "a.txt").open("a", encoding="utf-8") as handle:
        handle.write("dirty\n")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nScope: `src/b.txt`")
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert "src/a.txt" not in answered.output
    diff = hd_env.hd("diff", "w1")
    assert diff.returncode == 0, diff.output
    assert "src/b.txt" in diff.output
    assert "src/a.txt" not in diff.output


def test_ask_prompt_output_file(hd_env: HdEnv) -> None:
    """run_case ask_prompt_output_file (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    ask(hd_env, "w1", "Do the work.\n\nScope: `src/a.txt`")
    prompt = hd_env.single_agent_dir() / "last-prompt"
    assert prompt.is_file()
    values = [
        line[len("OUTPUT_FILE: ") :]
        for line in prompt.read_text(encoding="utf-8").splitlines()
        if line.startswith("OUTPUT_FILE: ")
    ]
    assert values, "prompt has no OUTPUT_FILE line"
    path = values[-1]
    prefix = f"{hd_env.run_root}/"
    assert path.startswith(prefix), f"OUTPUT_FILE path {path} is not under {prefix}"
    tail = prompt.read_text(encoding="utf-8").splitlines()[-2:]
    assert f"OUTPUT_FILE: {path}" in tail
    assert any("Write the payload" in line for line in tail)


def test_ask_spawns_sidekick(hd_env: HdEnv) -> None:
    """run_case ask_spawns_sidekick (test_ask.sh)."""
    (hd_env.repo / "sidekick-brief.md").write_text(
        "Do sidekick work.\n\nCheck: `true`\n", encoding="utf-8"
    )
    done_hook(hd_env, "sidekick done\nSTATUS: done")
    answered = ask(hd_env, "sk", "@sidekick-brief.md")
    assert answered.returncode == 0
    directory = hd_env.single_agent_dir()
    assert "roles/sidekick.md" in (directory / "start.args").read_text(encoding="utf-8")
    assert "roles/sidekick.md" in (hd_env.fake / "calls.log").read_text(encoding="utf-8")


def test_ask_sidekick_ignores_check_and_red(hd_env: HdEnv) -> None:
    spawn(hd_env, "sk", "sidekick")
    spawn(hd_env, "sc", "scout")
    done_hook(hd_env, "sidekick done\nSTATUS: done")
    answered = ask(
        hd_env, "sk", "Do check.\nCheck: verify login returns 200\nRed: verify login returns 200\n"
    )
    assert answered.returncode == 0
    assert "--- check:" not in answered.output
    assert state(hd_env, "sk.check").read_text(encoding="utf-8").strip() == ""
    rejected = hd_env.hd("ask", "sc", "Map it.\nCheck: `true`\n")
    assert rejected.returncode != 0
    assert (
        "readonly_check" in rejected.output
        or "Check: is not allowed for read-only role scout" in rejected.output
    )


def test_ask_scope_in_repo_without_index(hd_env: HdEnv) -> None:
    """run_case ask_scope_in_repo_without_index (test_ask.sh)."""
    import shutil

    shutil.rmtree(hd_env.repo / ".git")
    shutil.rmtree(hd_env.repo / "src")
    result = hd_env.git("init", "-q")
    assert result.returncode == 0, result.stderr
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('new.txt').write_text('n\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nScope: `new.txt`")
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert "fatal:" not in answered.output


def test_ask_check_gtimeout_fallback(hd_env: HdEnv) -> None:
    """run_case ask_check_gtimeout_fallback (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    narrow = hd_env.path_without("timeout", "gtimeout")
    answered = hd_env.hd(
        "ask", "w1", "Do the work.\n\nCheck: `test -f src/b.txt`", env={"PATH": narrow}
    )
    assert answered.returncode == 0, answered.output
    assert "--- check: test -f src/b.txt" in answered.output
    assert "exit=0" in answered.output
    assert "Check needs timeout or gtimeout" not in answered.output
    assert state(hd_env, "w1.check-exit").read_text(encoding="utf-8").strip() == "0"


def test_ask_check_without_timeout(hd_env: HdEnv) -> None:
    """run_case ask_check_without_timeout (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    narrow = hd_env.path_without("timeout", "gtimeout")
    answered = hd_env.hd("ask", "w1", "Do the work.\n\nCheck: `true`", env={"PATH": narrow})
    assert answered.returncode == 0, answered.output
    assert "Check needs timeout or gtimeout" not in answered.output
    assert "--- check: true\nexit=0" in answered.output
    assert hd_env.prompt_calls() == 1
    assert state(hd_env, "w1.check-exit").read_text(encoding="utf-8").strip() == "0"


def test_ask_without_timeout_no_check(hd_env: HdEnv) -> None:
    """run_case ask_without_timeout_no_check (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    narrow = hd_env.path_without("timeout", "gtimeout")
    answered = hd_env.hd("ask", "w1", "Do the work.", env={"PATH": narrow})
    assert answered.returncode == 0, answered.output
    assert "did it" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_check_without_backticks(hd_env: HdEnv) -> None:
    """run_case ask_check_without_backticks (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src').mkdir(exist_ok=True)\n"
        "Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: test -f src/b.txt  \nScope: `src/b.txt`")
    assert "--- check: test -f src/b.txt\nexit=0" in answered.output


def test_ask_concurrent(hd_env: HdEnv) -> None:
    """run_case ask_concurrent (test_ask.sh)."""
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    elsewhere = hd_env.root / "elsewhere"
    elsewhere.mkdir()
    result = hd_env.hd("spawn", "s3", "scout", "--cwd", str(elsewhere))
    assert result.returncode == 0, result.output
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('s1-'):\n"
        "    out = Path(os.environ['FAKE_DIR']) / 's2.out'\n"
        "    with out.open('w', encoding='utf-8') as handle:\n"
        "        subprocess.run(\n"
        "            [os.environ['HD'], 'ask', 's2', 'Other work.'],\n"
        "            stdout=handle,\n"
        "            stderr=subprocess.STDOUT,\n"
        "            text=True,\n"
        "        )\n"
        "    Path('src').mkdir(exist_ok=True)\n"
        "    Path('src/b.txt').write_text('b\\n', encoding='utf-8')\n"
        "elif target.startswith('s2-'):\n"
        "    Path('other.txt').write_text('other\\n', encoding='utf-8')\n"
        "turn(session, 'did it\\nSTATUS: done')\n",
    )
    ask(hd_env, "s3", "Before.")
    first = ask(hd_env, "s1", "Do the work.\n\nScope: `src/b.txt`")
    assert "--- concurrent: s2 " in first.output
    second = (hd_env.fake / "s2.out").read_text(encoding="utf-8")
    assert "--- concurrent: s1 " in second
    assert journal_entry(hd_env, "s1")["concurrent"] == ["s2"]
    assert journal_entry(hd_env, "s3")["concurrent"] == []
    time.sleep(1.05)
    later = ask(hd_env, "s2", "After.")
    assert "--- concurrent" not in later.output


def test_ask_worker_exclusivity_active_worker(hd_env: HdEnv) -> None:
    """run_case ask_worker_exclusivity_active_worker (test_ask.sh)."""
    root = hd_env.repo.resolve()
    driver = hd_env.root / "driver"
    driver.mkdir()
    result = hd_env.hd("spawn", "d1", "scout", "--cwd", str(driver))
    assert result.returncode == 0, result.output
    spawn(hd_env, "w1")
    sub = hd_env.hd("spawn", "w2", "worker", "--cwd", str(hd_env.repo / "src"))
    assert sub.returncode == 0, sub.output
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "rv1", "reviewer")
    spawn(hd_env, "sk1", "sidekick")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if not target.startswith('d1-'):\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "for name, brief in (\n"
        "    ('w1', 'Do the work.'),\n"
        "    ('w2', 'Do the work.'),\n"
        "    ('s1', 'Read src/a.txt.'),\n"
        "    ('rv1', 'Review src/a.txt.'),\n"
        "    ('sk1', 'Run a check.'),\n"
        "):\n"
        "    run = subprocess.run(\n"
        "        [os.environ['HD'], 'ask', name, brief], capture_output=True, text=True\n"
        "    )\n"
        "    (fake / f'{name}.rc').write_text(str(run.returncode), encoding='utf-8')\n"
        "    (fake / f'{name}.out').write_text(run.stdout + run.stderr, encoding='utf-8')\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )
    driven = ask(hd_env, "d1", "Drive the checks.")
    assert "STATUS: still_working" in driven.output
    fake = hd_env.fake
    assert (fake / "w1.rc").read_text(encoding="utf-8").strip() == "0"
    assert state(hd_env, "w1.ask-start").exists()
    no_state(hd_env, "w1.ask-end")

    assert (fake / "w2.rc").read_text(encoding="utf-8").strip() == "1"
    assert (
        f"hd: cannot ask worker w2: active ask in {root} (w1 (worker));"
        " wait for it to finish, or run w2 in its own git worktree (--cwd)"
    ) in (fake / "w2.out").read_text(encoding="utf-8")
    assert hd_env.prompt_calls("w2") == 0
    no_state(hd_env, "w2.ask-start")

    assert (fake / "s1.rc").read_text(encoding="utf-8").strip() == "1"
    assert (
        f"hd: cannot ask scout s1: active worker in {root} (w1 (worker));"
        " wait for it to finish, or run the worker in its own git worktree (--cwd)"
    ) in (fake / "s1.out").read_text(encoding="utf-8")
    assert hd_env.prompt_calls("s1") == 0
    no_state(hd_env, "s1.ask-start")

    for other, role in (("rv1", "reviewer"), ("sk1", "sidekick")):
        assert (fake / f"{other}.rc").read_text(encoding="utf-8").strip() == "1"
        assert (
            f"hd: cannot ask {role} {other}: active worker in {root} (w1 (worker));"
            " wait for it to finish, or run the worker in its own git worktree (--cwd)"
        ) in (fake / f"{other}.out").read_text(encoding="utf-8")
        assert hd_env.prompt_calls(other) == 0
        no_state(hd_env, f"{other}.ask-start")


def test_ask_worker_exclusivity_active_scouts(hd_env: HdEnv) -> None:
    """run_case ask_worker_exclusivity_active_scouts (test_ask.sh)."""
    root = hd_env.repo.resolve()
    driver = hd_env.root / "driver"
    driver.mkdir()
    result = hd_env.hd("spawn", "d1", "scout", "--cwd", str(driver))
    assert result.returncode == 0, result.output
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if not target.startswith('d1-'):\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "for name in ('s1', 's2', 'w2'):\n"
        "    run = subprocess.run(\n"
        "        [os.environ['HD'], 'ask', name, 'Read src/a.txt.']\n"
        "        if name != 'w2'\n"
        "        else [os.environ['HD'], 'ask', name, 'Do the work.'],\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "    )\n"
        "    (fake / f'{name}.rc').write_text(str(run.returncode), encoding='utf-8')\n"
        "    (fake / f'{name}.out').write_text(run.stdout + run.stderr, encoding='utf-8')\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )
    ask(hd_env, "d1", "Drive the checks.")
    fake = hd_env.fake
    assert (fake / "s1.rc").read_text(encoding="utf-8").strip() == "0"
    assert (fake / "s2.rc").read_text(encoding="utf-8").strip() == "0"
    assert (fake / "w2.rc").read_text(encoding="utf-8").strip() == "1"
    assert (
        f"hd: cannot ask worker w2: active ask in {root} (s1 (scout), s2 (scout));"
        " wait for it to finish, or run w2 in its own git worktree (--cwd)"
    ) in (fake / "w2.out").read_text(encoding="utf-8")
    assert hd_env.prompt_calls("w2") == 0
    no_state(hd_env, "w2.ask-start")


def test_ask_workers_separate_worktrees(hd_env: HdEnv) -> None:
    """run_case ask_workers_separate_worktrees (test_ask.sh)."""
    worktree = hd_env.root / "wt2"
    added = hd_env.git("worktree", "add", "-q", str(worktree), "-b", "wt2")
    assert added.returncode == 0, added.stderr
    spawn(hd_env, "w1")
    second = hd_env.hd("spawn", "w2", "worker", "--cwd", str(worktree))
    assert second.returncode == 0, second.output
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "if target.startswith('w1-'):\n"
        "    run = subprocess.run(\n"
        "        [\n"
        "            os.environ['HD'],\n"
        "            'ask',\n"
        "            'w2',\n"
        "            'Do the work.\\n\\nCheck: `bash tests/check.sh`\\nScope: `src/impl.txt`',\n"
        "        ],\n"
        "        capture_output=True,\n"
        "        text=True,\n"
        "    )\n"
        "    (fake / 'w2.rc').write_text(str(run.returncode), encoding='utf-8')\n"
        "    (fake / 'w2.out').write_text(run.stdout + run.stderr, encoding='utf-8')\n"
        "else:\n"
        "    other = fake.parent / 'wt2'\n"
        "    (other / 'tests').mkdir(parents=True, exist_ok=True)\n"
        "    (other / 'src').mkdir(parents=True, exist_ok=True)\n"
        "    (other / 'src/impl.txt').write_text('hello\\n', encoding='utf-8')\n"
        "    (other / 'tests/check.sh').write_text(\n"
        "        'grep -q hello src/impl.txt\\n', encoding='utf-8'\n"
        "    )\n"
        "turn(session, 'STATUS: done')\n",
    )
    first = ask(hd_env, "w1", "Do the work.")
    assert (hd_env.fake / "w2.rc").read_text(encoding="utf-8").strip() == "0"
    second_out = (hd_env.fake / "w2.out").read_text(encoding="utf-8")
    assert "--- concurrent" not in first.output
    assert "--- concurrent" not in second_out
    assert "--- red: Check exit=" in second_out
    assert journal_entry(hd_env, "w1")["concurrent"] == []
    assert journal_entry(hd_env, "w2")["concurrent"] == []
    assert (worktree / "src" / "impl.txt").read_text(encoding="utf-8").strip() == "hello"


def test_ask_stop_closes_open_ask(hd_env: HdEnv) -> None:
    """run_case ask_stop_closes_open_ask (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "turn(session, 'STATUS: done')\n",
    )
    timed_out = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: still_working" in timed_out.output
    assert state(hd_env, "w1.ask-start").exists()
    no_state(hd_env, "w1.ask-end")

    stopped = hd_env.hd("stop", "w1")
    assert stopped.returncode == 0, stopped.output
    assert state(hd_env, "w1.ask-end").exists()

    assert ask(hd_env, "w2", "Do it.").returncode == 0


def test_ask_failed_dispatch_closes_ask(hd_env: HdEnv) -> None:
    """run_case ask_failed_dispatch_closes_ask (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    sys.stderr.write('boom\\n')\n"
        "    raise SystemExit(1)\n"
        "turn(session, 'STATUS: done')\n",
    )
    failed = hd_env.hd("ask", "w1", "Do the work.")
    assert failed.returncode != 0
    assert "boom" in failed.output
    assert state(hd_env, "w1.ask-end").exists()
    assert ask(hd_env, "w2", "Do it.").returncode == 0


def test_ask_retry_send_failure_closes_ask(hd_env: HdEnv) -> None:
    """run_case ask_retry_send_failure_closes_ask (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    if attempt == 1:\n"
        "        turn(session, 'partial', 'error', 'overloaded')\n"
        "        raise SystemExit(0)\n"
        "    sys.stderr.write('retry send refused\\n')\n"
        "    raise SystemExit(7)\n"
        "turn(session, 'STATUS: done')\n",
    )
    failed = hd_env.hd("ask", "w1", "Do the work.")
    assert failed.returncode != 0
    assert "retry send refused" in failed.output
    assert "STATUS: still_working" not in failed.output
    assert hd_env.prompt_calls() == 2
    assert state(hd_env, "w1.ask-end").exists()
    assert ask(hd_env, "w2", "Do it.").returncode == 0
    no_state(hd_env, ".admit.lock")


def test_ask_autofix_send_failure_closes_ask(hd_env: HdEnv) -> None:
    """run_case ask_autofix_send_failure_closes_ask (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    if attempt == 1:\n"
        "        turn(session, 'did it\\nSTATUS: done')\n"
        "        raise SystemExit(0)\n"
        "    sys.stderr.write('autofix send refused\\n')\n"
        "    raise SystemExit(7)\n"
        "turn(session, 'STATUS: done')\n",
    )
    brief = "Do the work.\n\nCheck: `test -f src/missing.txt`"
    failed = hd_env.hd("ask", "w1", brief)
    assert failed.returncode != 0
    assert "--- autofix 1/2" in failed.output
    assert "autofix send refused" in failed.output
    assert "STATUS: still_working" not in failed.output
    assert hd_env.prompt_calls() == 2
    assert state(hd_env, "w1.ask-end").exists()
    assert ask(hd_env, "w2", "Do it.").returncode == 0
    no_state(hd_env, ".admit.lock")


def test_ask_autofix_timeout_keeps_ask_open(hd_env: HdEnv) -> None:
    """run_case ask_autofix_timeout_keeps_ask_open (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    if attempt == 1:\n"
        "        turn(session, 'did it\\nSTATUS: done')\n"
        "        raise SystemExit(0)\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "turn(session, 'STATUS: done')\n",
    )
    brief = "Do the work.\n\nCheck: `test -f src/missing.txt`"
    timed_out = ask(hd_env, "w1", brief)
    assert "--- autofix 1/2" in timed_out.output
    assert "STATUS: still_working" in timed_out.output
    assert "w1 was sent an autofix round" in timed_out.output
    assert hd_env.prompt_calls() == 2
    assert state(hd_env, "w1.ask-start").exists()
    no_state(hd_env, "w1.ask-end")

    blocked = hd_env.hd("ask", "w2", "Do it.")
    assert blocked.returncode == 1
    assert "active ask in" in blocked.output
    assert hd_env.prompt_calls() == 2


def test_ask_autofix_second_round_timeout_releases_lock(hd_env: HdEnv) -> None:
    """run_case ask_autofix_second_round_timeout_releases_lock (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt in (1, 2):\n"
        "    turn(session, 'still broken\\nSTATUS: done')\n"
        "    raise SystemExit(0)\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )
    answered = ask(hd_env, "w1", "Do the work.\n\nCheck: `test -f src/missing.txt`")
    assert "--- autofix 2/2" in answered.output
    assert "STATUS: still_working" in answered.output
    assert "unbound variable" not in answered.output
    no_state(hd_env, "w1.settle.lock")


def test_ask_second_ask_same_worker_refused(hd_env: HdEnv) -> None:
    """run_case ask_second_ask_same_worker_refused (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 1:\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "turn(session, 'STATUS: done')\n",
    )
    first = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: still_working" in first.output
    assert state(hd_env, "w1.ask-start").exists()
    no_state(hd_env, "w1.ask-end")

    second = hd_env.hd("ask", "w1", "Do the work again.")
    assert second.returncode == 1
    assert "previous ask is idle but unsettled" in second.output
    assert "hd wait w1" in second.output
    assert hd_env.prompt_calls() == 1
    no_state(hd_env, ".admit.lock")


def test_ask_fallback_switch_keeps_ask_state(hd_env: HdEnv) -> None:
    """run_case ask_fallback_switch_keeps_ask_state (test_ask.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\nprov m3\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}]}},
        }
    )
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "start = state_file('w1.ask-start')\n"
        "directory = start.parent\n"
        "if attempt == 1:\n"
        "    (fake / 'start-original').write_text(\n"
        "        start.read_text(encoding='utf-8'), encoding='utf-8'\n"
        "    )\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "elif attempt == 2:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    if (fake / 'start-original').read_text(encoding='utf-8') == start.read_text(\n"
        "        encoding='utf-8'\n"
        "    ):\n"
        "        (fake / 'start-kept').touch()\n"
        "    if (directory / 'w1.brief-validated').is_file():\n"
        "        (fake / 'brief-kept').touch()\n"
        "    if not (directory / 'w1.ask-end').is_file():\n"
        "        (fake / 'ask-still-open').touch()\n"
        "    turn(session, 'STATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "--- fallback:" in answered.output
    assert (hd_env.fake / "start-kept").exists()
    assert (hd_env.fake / "brief-kept").exists()
    assert (hd_env.fake / "ask-still-open").exists()
    assert state(hd_env, "w1.ask-end").exists()


def test_ask_fallback_missing_brief_keeps_ask(hd_env: HdEnv) -> None:
    """run_case ask_fallback_missing_brief_keeps_ask (test_ask.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}]}},
        }
    )
    spawned = spawn(hd_env, "w1")
    match = re.search(r" pane=(\S+)", spawned.output)
    assert match is not None
    pane = match.group(1)
    fallback_before = state(hd_env, "w1.fallback").read_text(encoding="utf-8")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "if attempt == 2:\n"
        "    brief = state_file('w1-01.brief')\n"
        "    (fake / 'mark-before').write_text(\n"
        "        (brief.parent / 'w1.mark').read_text(encoding='utf-8'), encoding='utf-8'\n"
        "    )\n"
        "    brief.rename(fake.parent / 'brief-kept')\n"
        "if attempt < 3:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    failed = hd_env.hd("ask", "w1", "Do the work.")
    assert failed.returncode != 0
    assert "cannot read the fallback brief" in failed.output
    assert "Traceback" not in failed.output
    assert len(hd_env.calls_matching("pane", "close")) == 0
    assert not (hd_env.fake / "panes" / pane / "closed").exists()
    assert state(hd_env, "w1.fallback").read_text(encoding="utf-8") == fallback_before
    assert (hd_env.fake / "mark-before").read_text(encoding="utf-8") == (
        state(hd_env, "w1.mark").read_text(encoding="utf-8")
    )
    no_state(hd_env, "w1.tried")
    assert state(hd_env, "w1.ask-start").exists()
    no_state(hd_env, "w1.ask-end")
    assert hd_env.prompt_calls() == 2

    kept = hd_env.root / "brief-kept"
    kept.rename(hd_env.run_dir / "w1-01.brief")
    recovered = hd_env.hd("wait", "w1", "--timeout", "30000")
    assert recovered.returncode == 0, recovered.output
    assert "--- fallback: prov/m1 → prov/m2" in recovered.output
    assert "STATUS: done" in recovered.output
    assert len(hd_env.calls_matching("pane", "close")) == 1
    assert hd_env.prompt_calls() == 3
    assert state(hd_env, "w1.ask-end").exists()


def test_ask_concurrent_admission_refuses_second(hd_env: HdEnv) -> None:
    """run_case ask_concurrent_admission_refuses_second (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    fake = Path(os.environ['FAKE_DIR'])\n"
        "    (fake / 'w1-prompt-open').touch()\n"
        "    deadline = time.monotonic() + 30\n"
        "    while time.monotonic() < deadline:\n"
        "        if (fake / 'w1-prompt-release').exists():\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "turn(session, 'STATUS: done')\n",
    )
    release = hd_env.fake / "w1-prompt-release"
    first = hd_env.popen("ask", "w1", "Do the work.")
    try:
        wait_for(hd_env.fake / "w1-prompt-open")
        assert state(hd_env, "w1.ask-start").exists()
        no_state(hd_env, "w1.ask-end")
        competing = hd_env.hd("ask", "w2", "Do the work.")
        assert competing.returncode == 1
        assert "cannot ask worker" in competing.output
        assert "active ask in" in competing.output
    finally:
        release.touch()
        first_run = hd_env.collected(first)
    assert first_run.returncode == 0, first_run.output
    assert "STATUS: done" in first_run.output
    assert hd_env.prompt_calls() == 1
    assert state(hd_env, "w1.ask-end").exists()
    no_state(hd_env, ".admit.lock")


def test_ask_concurrent_admission_accepts_finished_ask(hd_env: HdEnv) -> None:
    """run_case ask_concurrent_admission_accepts_finished_ask (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    fake = Path(os.environ['FAKE_DIR'])\n"
        "    (fake / 'w1-prompt-open').touch()\n"
        "    deadline = time.monotonic() + 30\n"
        "    while time.monotonic() < deadline:\n"
        "        if (fake / 'w1-prompt-release').exists():\n"
        "            break\n"
        "        time.sleep(0.05)\n"
        "turn(session, 'STATUS: done')\n",
    )
    hd_env.hook(
        "on-agent-get",
        "target = sys.argv[1]\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "if target.startswith('w2-') and (fake / 'hold-w2-status').exists():\n"
        "    (fake / 'w2-at-status').touch()\n"
        "    deadline = time.monotonic() + 30\n"
        "    while time.monotonic() < deadline:\n"
        "        if (fake / 'w2-go').exists():\n"
        "            break\n"
        "        time.sleep(0.05)\n",
    )
    (hd_env.fake / "hold-w2-status").touch()
    release = hd_env.fake / "w1-prompt-release"
    first = hd_env.popen("ask", "w1", "First work.")
    second = hd_env.popen("ask", "w2", "Second work.")
    try:
        wait_for(hd_env.fake / "w1-prompt-open")
        assert state(hd_env, "w1.ask-start").exists()
        no_state(hd_env, "w1.ask-end")
        wait_for(hd_env.fake / "w2-at-status")
        no_state(hd_env, "w2.ask-start")
    finally:
        release.touch()
        first_run = hd_env.collected(first)
        (hd_env.fake / "w2-go").touch()
        second_run = hd_env.collected(second)
    assert first_run.returncode == 0, first_run.output
    assert state(hd_env, "w1.ask-end").exists()
    assert second_run.returncode == 0, second_run.output
    assert "cannot ask worker" not in second_run.output
    assert "STATUS: done" in second_run.output
    assert hd_env.prompt_calls() == 2
    assert state(hd_env, "w2.ask-end").exists()


def test_ask_dead_agent_stale_marker(hd_env: HdEnv) -> None:
    """run_case ask_dead_agent_stale_marker (test_ask.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "if attempt == 1:\n"
        "    Path('tests').mkdir(exist_ok=True)\n"
        "    Path('src').mkdir(exist_ok=True)\n"
        "    Path('src/impl.txt').write_text('hello\\n', encoding='utf-8')\n"
        "    Path('tests/check.sh').write_text(\n"
        "        'grep -q hello src/impl.txt\\n', encoding='utf-8'\n"
        "    )\n"
        "    Path('outside.txt').write_text('outside\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    timed_out = ask(hd_env, "w1", "Do the work.")
    assert timed_out.returncode == 0
    dead = hd_env.agent_dir("w1")
    import shutil

    shutil.rmtree(dead)
    no_state(hd_env, "w1.ask-end")

    second = ask(
        hd_env, "w2", "Do the work.\n\nCheck: `bash tests/check.sh`\nScope: `src/impl.txt`"
    )
    assert "--- concurrent" not in second.output
    assert journal_entry(hd_env, "w2")["concurrent"] == []
    assert "--- autofix 1/2: outside Scope: outside.txt" in second.output
    assert "--- red: Check exit=" in second.output


def test_ask_skill_worktree_docs(hd_env: HdEnv) -> None:
    """run_case ask_skill_worktree_docs (test_ask.sh)."""
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "git worktree add" in skill
    assert "herdr worktree create" in skill
    assert "hd spawn <name> worker --cwd <dir>" in skill
    assert "at most one worker per worktree" in skill
    assert "`hd ask` refuses a worker while another ask is active in the same git worktree" in skill
    assert "parallel read-only asks in the same tree appear under `--- concurrent`" in skill
    assert "ballooning context" in skill.splitlines()[49]


# --- claims and red gates --------------------------------------------------


def test_ask_claims_multiline_quote(hd_env: HdEnv) -> None:
    """run_case ask_claims_multiline_quote (test_ask.sh)."""
    setup_claims(hd_env, '- `src/m.txt:1-2` — `foo("bar")`')
    (hd_env.repo / "src" / "m.txt").write_text('foo(\n  "bar")\n', encoding="utf-8")
    answered = ask(hd_env, "w1", "Read src/m.txt.")
    assert "--- claims: 1 cited, 0 not found" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_line_ref_quote(hd_env: HdEnv) -> None:
    """run_case ask_claims_line_ref_quote (test_ask.sh)."""
    setup_claims(hd_env, "- `src/a.txt:5` — `:6`")
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- claims: 0 cited, 0 not found" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_git_ref(hd_env: HdEnv) -> None:
    """run_case ask_claims_git_ref (test_ask.sh)."""
    commit_old_version(hd_env)
    setup_claims(hd_env, "- `HEAD~1:src/old.txt:2` — `old2`")
    (hd_env.repo / "src" / "old.txt").unlink()
    answered = ask(hd_env, "w1", "Read src/old.txt.")
    assert "--- claims: 1 cited, 0 not found; 0 absent, 0 found in repo" in answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_git_tag_ref(hd_env: HdEnv) -> None:
    """run_case ask_claims_git_tag_ref (test_ask.sh)."""
    commit_old_version(hd_env)
    setup_claims(hd_env, "- `old-tag:./src/old.txt:3` — `old3`")
    (hd_env.repo / "src" / "old.txt").unlink()
    answered = ask(hd_env, "w1", "Read src/old.txt.")
    assert "--- claims: 1 cited, 0 not found; 0 absent, 0 found in repo" in answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_git_ref_errors(hd_env: HdEnv) -> None:
    """run_case ask_claims_git_ref_errors (test_ask.sh)."""
    commit_old_version(hd_env)
    setup_claims(
        hd_env,
        "- `HEAD~1:src/old.txt:2` — `l9`\n"
        "- `nosuchref:src/old.txt:1` — `old1`\n"
        "- `HEAD~1:src:1` — `x`",
    )
    (hd_env.repo / "src" / "old.txt").unlink()
    answered = ask(hd_env, "w1", "Read src/old.txt.")
    assert "--- autofix 1/2: claims: 3 not found" in answered.output
    assert journal_entry(hd_env)["autofix_reasons"] == ["claims"]
    assert "--- claims: 3 cited, 3 not found; 0 absent, 0 found in repo" in answered.output
    assert "HEAD~1:src/old.txt:2 `l9`: not within 3 lines" in answered.output
    assert "nosuchref:src/old.txt:1 `old1`: no such file" in answered.output
    assert "HEAD~1:src:1 `x`: no such file" in answered.output
    assert hd_env.prompt_calls() == 3


def test_ask_claims_git_ref_large_blob(hd_env: HdEnv) -> None:
    """run_case ask_claims_git_ref_large_blob (test_ask.sh)."""
    body = "first\nlarge-target-line\n" + "".join(
        f"padding-line-{index:04d}-{'x' * 36}\n" for index in range(4000)
    )
    (hd_env.repo / "src" / "big.txt").write_text(body, encoding="utf-8")
    commit(hd_env, "src/big.txt", message="big")
    empty_commit(hd_env, "after")
    setup_claims(hd_env, "- `HEAD~1:src/big.txt:2` — `large-target-line`")
    (hd_env.repo / "src" / "big.txt").unlink()
    answered = ask(hd_env, "w1", "Read src/big.txt.")
    assert "--- claims: 1 cited, 0 not found; 0 absent, 0 found in repo" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_bad_and_found_no_leak(hd_env: HdEnv) -> None:
    """run_case ask_claims_bad_and_found_no_leak (test_ask.sh)."""
    setup_claims(hd_env, "- `src/a.txt:1` — `l10`\nABSENT: `foundNeedle`")
    (hd_env.repo / "src" / "needle.txt").write_text("foundNeedle\n", encoding="utf-8")
    hd_env.git("add", "src/needle.txt")
    ask(hd_env, "w1", "Check both.")
    lines = hd_env.agent_prompt_text().splitlines()
    start = next(
        index for index, line in enumerate(lines) if "These citations in OUTPUT_FILE" in line
    )
    end = next(index for index, line in enumerate(lines) if "These ABSENT strings" in line)
    section = "\n".join(lines[start + 1 : end])
    assert "src/a.txt:1" in section
    assert "ABSENT" not in section


def test_ask_claims_mass_missing_bailout(hd_env: HdEnv) -> None:
    """run_case ask_claims_mass_missing_bailout (test_ask.sh)."""
    lines = "\n".join(f"- `src/m{index}.txt:1` — `x`" for index in range(1, 21))
    setup_claims(hd_env, lines)
    answered = ask(hd_env, "w1", "Find the modules.")
    assert (
        "--- autofix skipped: claims: 20/20 citations have no such file"
        " (likely wrong ref, path prefix, or cwd)" in answered.output
    )
    assert "--- autofix 1/2" not in answered.output
    assert "--- claims: 20 cited, 20 not found" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_autofix_cap(hd_env: HdEnv) -> None:
    """run_case ask_claims_autofix_cap (test_ask.sh)."""
    lines = "\n".join("- `src/a.txt:1` — `l10`" for _ in range(25))
    setup_claims(hd_env, lines)
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- autofix 1/2: claims: 25 not found" in answered.output
    prompt = hd_env.agent_prompt_text()
    assert "...and 5 more not shown" in prompt
    assert prompt.count("not within 3 lines") == 20


def test_ask_claims_found_autofix_cap(hd_env: HdEnv) -> None:
    """run_case ask_claims_found_autofix_cap (test_ask.sh)."""
    (hd_env.repo / "src" / "strings.txt").write_text(
        "".join(f"needle{index}\n" for index in range(1, 26)), encoding="utf-8"
    )
    hd_env.git("add", "src/strings.txt")
    lines = "\n".join(f"ABSENT: `needle{index}`" for index in range(1, 26))
    setup_claims(hd_env, lines)
    answered = ask(hd_env, "w1", "Find the needles.")
    assert "--- autofix 1/2: claims: 25 absent found" in answered.output
    prompt = hd_env.agent_prompt_text()
    assert "...and 5 more not shown" in prompt
    assert prompt.count("ABSENT `needle") == 20


def test_ask_claims_c1(hd_env: HdEnv) -> None:
    """run_case ask_claims_c1 (test_ask.sh)."""
    setup_claims(hd_env, "- `src/a.txt:5` — `l5`")
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- claims: 1 cited, 0 not found; 0 absent, 0 found in repo" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_c2(hd_env: HdEnv) -> None:
    """run_case ask_claims_c2 (test_ask.sh)."""
    setup_claims(hd_env, "- `src/a.txt:2` — `l9`", "- `src/a.txt:9` — `l9`")
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- autofix 1/2: claims: 1 not found" in answered.output
    assert "--- claims: 1 cited, 0 not found" in answered.output
    prompt = hd_env.agent_prompt_text()
    assert "src/a.txt:2" in prompt
    assert "not within 3 lines" in prompt
    assert hd_env.prompt_calls() == 2


def test_ask_claims_c3(hd_env: HdEnv) -> None:
    """run_case ask_claims_c3 (test_ask.sh)."""
    setup_claims(
        hd_env,
        "`src/a.txt:2` — `l5`\n`src/a.txt:2–3` — `l6`\n`src/missing.txt:1` — `x`",
    )
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- claims: 3 cited, 1 not found; 0 absent, 0 found in repo" in answered.output
    assert "src/missing.txt:1 `x`: no such file" in answered.output
    assert "--- autofix 2/2: claims: 1 not found" in answered.output
    assert hd_env.prompt_calls() == 3


def test_ask_claims_c4(hd_env: HdEnv) -> None:
    """run_case ask_claims_c4 (test_ask.sh)."""
    setup_claims(hd_env, "ABSENT: `callFoo(`", "callFoo( occurs in tests/x_test.go:1, a test")
    (hd_env.repo / "tests").mkdir()
    (hd_env.repo / "tests" / "x_test.go").write_text("callFoo()\n", encoding="utf-8")
    hd_env.git("add", "tests/x_test.go")
    answered = ask(hd_env, "w1", "Find callFoo.")
    assert "--- autofix 1/2: claims: 1 absent found" in answered.output
    assert "tests/x_test.go:1" in hd_env.agent_prompt_text()
    assert "--- claims: 0 cited, 0 not found; 0 absent, 0 found in repo" in answered.output
    assert hd_env.prompt_calls() == 2


def test_ask_claims_c5(hd_env: HdEnv) -> None:
    """run_case ask_claims_c5 (test_ask.sh)."""
    setup_claims(hd_env, "ABSENT: `neverThere`")
    (hd_env.repo / "src" / "untracked.txt").write_text("neverThere\n", encoding="utf-8")
    answered = ask(hd_env, "w1", "Find neverThere.")
    assert "--- autofix" not in answered.output
    assert "--- claims: 0 cited, 0 not found; 1 absent, 0 found in repo" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_c6(hd_env: HdEnv) -> None:
    """run_case ask_claims_c6 (test_ask.sh)."""
    setup_claims(hd_env, "- `src/a.txt:2` — `l9`", role="worker")
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- claims" not in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_c7(hd_env: HdEnv) -> None:
    """run_case ask_claims_c7 (test_ask.sh)."""
    setup_claims(hd_env, "- `src/a.txt:5` — `l5`")
    ask(hd_env, "w1", "Read src/a.txt.")
    assert journal_entry(hd_env)["claims"] == {
        "cited": 1,
        "bad": 0,
        "absent": 0,
        "found": 0,
    }
    spawn(hd_env, "w2")
    claims_hook(hd_env, "- `src/a.txt:2` — `l9`")
    ask(hd_env, "w2", "Read src/a.txt.")
    worker_entry = journal_entry(hd_env)
    assert "claims" in worker_entry and worker_entry["claims"] is None
    done_hook(hd_env, payload=False)
    answered = ask(hd_env, "w1", "Read src/a.txt.")
    assert "--- claims" not in answered.output
    last = journal_entry(hd_env)
    assert "claims" in last and last["claims"] is None


def test_ask_claims_reviewer(hd_env: HdEnv) -> None:
    """run_case ask_claims_reviewer (test_ask.sh)."""
    setup_claims(
        hd_env,
        "### F1 [high] wrong value\n`src/a.txt:2` — `l9`",
        "`src/a.txt:9` — `l9`",
        role="reviewer",
    )
    answered = ask(hd_env, "w1", "Review src/a.txt.")
    assert "--- autofix 1/2: claims: 1 not found" in answered.output
    assert "--- claims: 1 cited, 0 not found" in answered.output
    assert hd_env.prompt_calls() == 2


def test_ask_claims_reviewer_no_findings(hd_env: HdEnv) -> None:
    """run_case ask_claims_reviewer_no_findings (test_ask.sh)."""
    setup_claims(hd_env, "## Findings\nNo findings.\n## Checked\n- src/a.txt", role="reviewer")
    answered = ask(hd_env, "w1", "Review src/a.txt.")
    assert "--- autofix" not in answered.output
    assert "STATUS: done" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_claims_reviewer_absent(hd_env: HdEnv) -> None:
    """run_case ask_claims_reviewer_absent (test_ask.sh)."""
    setup_claims(
        hd_env,
        "ABSENT: `callFoo(`",
        "callFoo( occurs in tests/x_test.go:1, a test",
        role="reviewer",
    )
    (hd_env.repo / "tests").mkdir()
    (hd_env.repo / "tests" / "x_test.go").write_text("callFoo()\n", encoding="utf-8")
    hd_env.git("add", "tests/x_test.go")
    answered = ask(hd_env, "w1", "Find callFoo.")
    assert "--- autofix 1/2: claims: 1 absent found" in answered.output
    assert "--- claims: 0 cited, 0 not found; 0 absent, 0 found in repo" in answered.output
    assert hd_env.prompt_calls() == 2


def test_ask_claims_advisor(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    setup_claims(
        hd_env,
        "### M1 wrong value\n`src/a.txt:2` — `l9`",
        "`src/a.txt:9` — `l9`",
        role="advisor",
    )
    answered = ask(hd_env, "w1", "Advise on src/a.txt.")
    assert "--- autofix 1/2: claims: 1 not found" in answered.output
    assert "--- claims: 1 cited, 0 not found" in answered.output
    assert hd_env.prompt_calls() == 2


def test_ask_claims_scout_needs_decision(hd_env: HdEnv) -> None:
    """run_case ask_claims_scout_needs_decision (test_ask.sh)."""
    (hd_env.repo / "src" / "a.txt").write_text(
        "".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8"
    )
    spawn(hd_env, "w1", "scout")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "if attempt == 1:\n"
        "    path = payload_path(target)\n"
        "    (fake / f'{target}.payload').write_text(path + '\\n', encoding='utf-8')\n"
        "    Path(path).write_text('`src/a.txt:2` — `l9`\\n', encoding='utf-8')\n"
        "else:\n"
        "    stored = (fake / f'{target}.payload').read_text(encoding='utf-8').strip()\n"
        "    Path(stored).write_text('`src/a.txt:9` — `l9`\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: needs_decision\\nQUESTION: Pick prefix A or B?')\n",
    )
    answered = ask(hd_env, "w1", "Map src/a.txt and surface open choices.")
    assert "--- autofix 1/2: claims: 1 not found" in answered.output
    assert "--- claims: 1 cited, 0 not found" in answered.output
    assert "STATUS: needs_decision" in answered.output
    assert "QUESTION: Pick prefix A or B?" in answered.output
    assert hd_env.prompt_calls() == 2


def test_ask_scope_reviewer_without_scope(hd_env: HdEnv) -> None:
    """run_case ask_scope_reviewer_without_scope (test_ask.sh)."""
    spawn(hd_env, "w1", "reviewer")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src/a.txt').write_text('changed\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Review the change.")
    assert "--- scope: 1 changed, 1 outside Scope" in answered.output
    assert "src/a.txt" in answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_scope_advisor_without_scope(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    spawn(hd_env, "adv", "advisor")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src/a.txt').write_text('changed\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = ask(hd_env, "adv", "Advise on the change.")
    assert "--- scope: 1 changed, 1 outside Scope" in answered.output
    assert "src/a.txt" in answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_autofix_scope_reviewer(hd_env: HdEnv) -> None:
    """run_case ask_autofix_scope_reviewer (test_ask.sh)."""
    spawn(hd_env, "w1", "reviewer")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src/a.txt').write_text('changed\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Review the change.\n\nScope: `src/b.txt`")
    assert "--- autofix 1/2: outside Scope: src/a.txt" in answered.output


def test_ask_scope_worker_without_scope(hd_env: HdEnv) -> None:
    """run_case ask_scope_worker_without_scope (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src/a.txt').write_text('changed\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "--- scope" not in answered.output


def test_ask_scope_scout_without_scope(hd_env: HdEnv) -> None:
    """run_case ask_scope_scout_without_scope (test_ask.sh)."""
    spawn(hd_env, "w1", "scout")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('src/a.txt').write_text('changed\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Read the change.")
    assert "--- scope: 1 changed, 1 outside Scope" in answered.output
    assert "src/a.txt" in answered.output
    assert "--- autofix" not in answered.output
    assert hd_env.prompt_calls() == 1


def commit_old_version(env: HdEnv) -> None:
    (env.repo / "src" / "old.txt").write_text("old1\nold2\nold3\n", encoding="utf-8")
    commit(env, "src/old.txt", message="old")
    empty_commit(env, "after")
    tagged = env.git("tag", "old-tag", "HEAD~1")
    assert tagged.returncode == 0, tagged.stderr


# --- test_ask.sh: red gate ------------------------------------------------


def test_unmanaged_worktree_check_environment(hd_env: HdEnv) -> None:
    spawn(hd_env, "w1", "worker")
    done_hook(hd_env)
    log = hd_env.root / "unmanaged-env.json"
    code = f"import json,os; open({str(log)!r},'w').write(json.dumps(dict(os.environ)))"
    result = hd_env.hd(
        "ask",
        "w1",
        f"Do the work.\n\nCheck: `python3 -c {code!r}`",
        env={"MY_SENTINEL": "keep", "HD_WORKTREE_SLOT": "99", "HD_MAIN_ROOT": "stale"},
    )
    assert result.returncode == 0, result.output
    recorded = json.loads(log.read_text())
    assert recorded["MY_SENTINEL"] == "keep"
    assert not any(key == "HD_MAIN_ROOT" or key.startswith("HD_WORKTREE_") for key in recorded)


def test_worktree_check_and_red_environment(hd_env: HdEnv) -> None:
    created = hd_env.hd("wt", "create", "feat-a")
    assert created.returncode == 0, created.output
    old = Path(created.output.strip())
    root = hd_env.root / "moved"
    assert hd_env.git("worktree", "move", str(old), str(root)).returncode == 0
    subdir = root / "subdir"
    subdir.mkdir()
    spawned = hd_env.hd("spawn", "w1", "worker", "--cwd", str(subdir))
    assert spawned.returncode == 0, spawned.output
    log = hd_env.root / "check-env.log"
    expected = {
        "MY_SENTINEL": "keep",
        "HD_MAIN_ROOT": str(hd_env.repo.resolve()),
        "HD_WORKTREE_PATH": str(root),
        "HD_WORKTREE_NAME": "feat-a",
        "HD_WORKTREE_BRANCH": "feat-a",
        "HD_WORKTREE_SLOT": "1",
    }
    command = "python3 -c " + repr(
        "import json,os; "
        + f"open({str(log)!r},'a').write(json.dumps(dict(os.environ))+'\\n'); "
        + "raise SystemExit(not os.path.exists('../src/impl.txt'))"
    )
    hd_env.hook(
        "on-prompt",
        f"root = Path({str(root)!r})\n"
        "(root / 'src/impl.txt').write_text('hello')\n"
        "(root / 'tests').mkdir(exist_ok=True)\n"
        "(root / 'tests/test_new.py').write_text('test')\n"
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'STATUS: done')\n",
    )
    result = hd_env.hd(
        "ask",
        "w1",
        f"Do the work.\n\nCheck: `{command}`\nRed: `{command} && true`",
        env={"MY_SENTINEL": "keep", "HD_WORKTREE_SLOT": "99", "HD_IN_FINISH": "1"},
    )
    assert result.returncode == 0, result.output
    assert "--- red:" in result.output, result.output
    records = [json.loads(line) for line in log.read_text().splitlines()]
    assert len(records) >= 2, result.output
    for record in records:
        assert all(record.get(key) == value for key, value in expected.items())
        assert "HD_IN_FINISH" not in record


def test_ask_red_added(hd_env: HdEnv) -> None:
    """run_case ask_red_added (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env)
    answered = ask_red(hd_env)
    assert "--- red: Check exit=2 with 1 implementation files" in answered.output
    assert_after_line(answered.output, "--- check: bash tests/check.sh", "exit=0", "red")
    assert hd_env.prompt_calls() == 1
    assert (hd_env.repo / "src" / "impl.txt").read_text(encoding="utf-8").strip() == "hello"
    assert not (hd_env.run_dir / "w1.red").exists()


def test_ask_red_autofix(hd_env: HdEnv) -> None:
    """run_case ask_red_autofix (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env, first_pass=True)
    answered = ask_red(hd_env)
    assert "--- autofix 1/2: red: tests pass without the implementation" in answered.output
    assert journal_entry(hd_env)["autofix_reasons"] == ["red"]
    assert "--- red: Check exit=2" in answered.output
    assert "src/impl.txt" in hd_env.agent_prompt_text()
    assert hd_env.prompt_calls() == 2


def test_ask_red_modified(hd_env: HdEnv) -> None:
    """run_case ask_red_modified (test_ask.sh)."""
    (hd_env.repo / "src" / "impl.txt").write_text("old\n", encoding="utf-8")
    commit(hd_env, "src/impl.txt", message="implementation")
    spawn(hd_env, "w1")
    red_hook(hd_env)
    answered = ask_red(hd_env)
    assert "--- red: Check exit=1 with 1 implementation files" in answered.output
    assert (hd_env.repo / "src" / "impl.txt").read_text(encoding="utf-8").strip() == "hello"


def test_ask_red_skip(hd_env: HdEnv) -> None:
    """run_case ask_red_skip (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env, first_pass=True)
    answered = ask_red(hd_env, "\nRed: skip")
    assert "--- red" not in answered.output
    assert not hd_env.has_state("w1.red-cmd")
    assert hd_env.prompt_calls() == 1


def test_ask_red_test_only(hd_env: HdEnv) -> None:
    """run_case ask_red_test_only (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env, test_only=True)
    answered = ask_red(hd_env)
    assert "--- red" not in answered.output


def test_ask_red_e2e_spec_and_docs(hd_env: HdEnv) -> None:
    """run_case ask_red_e2e_spec_and_docs (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env, extra=True)
    answered = ask_red(hd_env)
    assert "--- red: Check exit=2 with 1 implementation files" in answered.output


def test_ask_red_tests_and_docs_only(hd_env: HdEnv) -> None:
    """run_case ask_red_tests_and_docs_only (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env, test_only=True, extra=True)
    answered = ask_red(hd_env)
    assert "--- red" not in answered.output


def test_ask_red_failed_status(hd_env: HdEnv) -> None:
    """run_case ask_red_failed_status (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env, status="failed")
    answered = ask_red(hd_env)
    assert "--- red" not in answered.output


def test_ask_red_interrupted(hd_env: HdEnv) -> None:
    """run_case ask_red_interrupted (test_ask.sh)."""
    spawn(hd_env, "w1")
    red = hd_env.run_dir / "w1.red"
    (red / "files" / "src").mkdir(parents=True)
    (red / "list").write_text("modified\tsrc/impl.txt\n", encoding="utf-8")
    (red / "files" / "src" / "impl.txt").write_text("saved\n", encoding="utf-8")
    (hd_env.repo / "src" / "impl.txt").write_text("base\n", encoding="utf-8")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('tests').mkdir(exist_ok=True)\n"
        "Path('tests/check.sh').write_text('true\\n', encoding='utf-8')\n"
        "Path('src/seen.txt').write_text(\n"
        "    Path('src/impl.txt').read_text(encoding='utf-8'), encoding='utf-8'\n"
        ")\n"
        "turn(session, 'STATUS: failed')\n",
    )
    answered = ask_red(hd_env)
    assert "hd: restored 1 files from an interrupted red run" in answered.output
    assert (hd_env.repo / "src" / "seen.txt").read_text(encoding="utf-8").strip() == "saved"


def test_ask_red_journal(hd_env: HdEnv) -> None:
    """run_case ask_red_journal (test_ask.sh)."""
    spawn(hd_env, "w1")
    red_hook(hd_env)
    ask_red(hd_env)
    assert journal_entry(hd_env)["red_exit"] == 2
    red_hook(hd_env, test_only=True)
    (hd_env.repo / "tests" / "check.sh").unlink()
    ask_red(hd_env)
    last = journal_entry(hd_env)
    assert "red_exit" in last and last["red_exit"] is None


def test_ask_red_error(hd_env: HdEnv) -> None:
    """run_case ask_red_error (test_ask.sh)."""
    (hd_env.repo / "src" / "impl.txt").write_text("old\n", encoding="utf-8")
    commit(hd_env, "src/impl.txt", message="implementation")
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "Path('tests').mkdir(exist_ok=True)\n"
        "Path('tests/check.sh').write_text('true\\n', encoding='utf-8')\n"
        "Path('src/impl.txt').unlink()\n"
        "Path('src/impl.txt').mkdir()\n"
        "Path('src/impl.txt/a').write_text('x\\n', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    answered = ask_red(hd_env)
    assert "STATUS: done" in answered.output
    assert "--- red: error exit=1" in answered.output
    assert "cannot revert directory src/impl.txt as a file" in answered.output
    assert hd_env.prompt_calls() == 1
    assert (hd_env.repo / "src" / "impl.txt" / "a").read_text(encoding="utf-8").strip() == "x"
    assert journal_entry(hd_env)["red_exit"] is None


def test_ask_no_wait_rejects_invalid_brief_before_dispatch(hd_env: HdEnv) -> None:
    """run_case ask_no_wait_rejects_invalid_brief_before_dispatch (test_ask.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    (hd_env.repo / "invalid-brief.md").write_text(
        "Goal: add a widget. Context: none. Decisions: none. Requirements: R1."
        " Acceptance: a -> b. Scope: `src/`. Check: `true`\n",
        encoding="utf-8",
    )
    rejected = hd_env.hd("ask", "w1", "@invalid-brief.md", "--no-wait")
    assert rejected.returncode == 1
    assert "missing section(s) on their own line:" in rejected.output
    assert hd_env.prompt_calls() == 0
    no_state(hd_env, "w1.ask-start")


def test_ask_no_wait_prompt_failure_closes_ask(hd_env: HdEnv) -> None:
    """run_case ask_no_wait_prompt_failure_closes_ask (test_ask.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "sys.stderr.write('pane vanished\\n')\n"
        "raise SystemExit(7)\n",
    )
    failed = hd_env.hd("ask", "w1", "Q1", "--no-wait")
    assert failed.returncode != 0
    assert "pane vanished" in failed.output
    assert state(hd_env, "w1.ask-end").exists()
    assert not (hd_env.run_root / "journal.jsonl").exists()


def test_claims_tilde_path_under_home(hd_env: HdEnv) -> None:
    """run_case claims_tilde_path_under_home (test_ask.sh)."""
    home = hd_env.root / "home"
    home.mkdir(exist_ok=True)
    (home / "ext-note.txt").write_text("base\ntarget line\n", encoding="utf-8")
    hd_env.env["HOME"] = str(home)
    setup_claims(hd_env, "`~/ext-note.txt:2` — `target line`")
    answered = ask(hd_env, "w1", "Read ~/ext-note.txt.")
    assert "--- claims: 1 cited, 0 not found" in answered.output


# --- test_brief_gate.sh ----------------------------------------------------


VALID_BRIEF = """Goal: add two observable behaviors.
Context:
- `src/a.txt` holds the input the executor reads first.
Decisions:
- D1: keep the change inside the two source files.
Requirements:
- R1: the first behavior is observable.
- R2: the second behavior is observable.
Removes: nothing
Traps:
- none — fixture
Acceptance:
- Seam: the command under test.
- R1: input-a → expected-a
- R2: input-b → expected-b
Scope: `src/a.txt` `src/b.txt`
Check: `test -f src/a.txt`
"""

SHORTHAND_BRIEF = """Goal: add three observable behaviors.
Context:
- `src/a.txt` holds the input.
Decisions:
- D1: keep the change small.
Requirements:
- R1: the first behavior is observable.
- R2: the second behavior is observable.
- R3: the third behavior is observable.
Acceptance: tests for R1-R3
Scope: `src/a.txt`
Check: `true`
"""


def write_brief(env: HdEnv, name: str, text: str) -> str:
    (env.repo / name).write_text(text, encoding="utf-8")
    return f"@{name}"


def emit_brief(
    env: HdEnv,
    name: str,
    *,
    requirements: str = (
        "Requirements:\n- R1: the first behavior is observable."
        "\n- R2: the second behavior is observable."
    ),
    removes: str = "Removes: nothing",
    traps: str = "Traps:\n- none — fixture",
    acceptance: str = (
        "Acceptance:\n- Seam: cli\n- R1: input-a → expected-a\n- R2: input-b → expected-b"
    ),
    check: str = "Check: `test -f src/a.txt`",
) -> str:
    text = (
        "Goal: add two observable behaviors.\n"
        "Context:\n- `src/a.txt` holds the input.\n"
        "Decisions:\n- D1: keep the change small.\n"
        f"{requirements}\n{removes}\n{traps}\n{acceptance}\n"
        f"Scope: `src/a.txt`\n{check}\n"
    )
    return write_brief(env, name, text)


def test_brief_gate_r1_missing(hd_env: HdEnv) -> None:
    """run_case brief_gate_r1_missing (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = write_brief(
        hd_env,
        "one-line-brief.md",
        "Goal: add a widget. Context: none. Decisions: none. Requirements: R1."
        " Acceptance: a -> b. Scope: `src/`. Check: `true`\n",
    )
    rejected = hd_env.hd("ask", "w1", reference)
    assert rejected.returncode != 0
    assert "missing section(s) on their own line:" in rejected.output
    assert hd_env.prompt_calls() == 0
    assert hd_env.state_entries("w1-01.brief") == []


def test_brief_gate_r1_shorthand(hd_env: HdEnv) -> None:
    """run_case brief_gate_r1_shorthand (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = write_brief(hd_env, "shorthand-brief.md", SHORTHAND_BRIEF)
    rejected = hd_env.hd("ask", "w1", reference)
    assert rejected.returncode != 0
    assert 'Acceptance needs at least 3 "input → expected" case line(s)' in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r1_scope(hd_env: HdEnv) -> None:
    """run_case brief_gate_r1_scope (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = write_brief(
        hd_env,
        "no-backtick-scope.md",
        "Goal: move the stage.\n"
        "Context:\n- `src/a.txt` holds the input.\n"
        "Decisions:\n- D1: keep the change inside the task.\n"
        "Requirements:\n- R1: moving it works.\n"
        "Acceptance:\n- R1: running x → prints y\n"
        "Scope: internal/stage/\n"
        "Check: `true`\n",
    )
    rejected = hd_env.hd("ask", "w1", reference)
    assert rejected.returncode != 0
    assert "Scope needs at least one backticked path" in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r2_valid(hd_env: HdEnv) -> None:
    """run_case brief_gate_r2_valid (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = write_brief(hd_env, "valid-brief.md", VALID_BRIEF)
    answered = ask(hd_env, "w1", reference)
    assert "STATUS: done" in answered.output
    assert hd_env.prompt_calls() == 1


def test_ask_accepts_exact_scope_path_with_unicode_line_separator(hd_env: HdEnv) -> None:
    path = "released\u2028notes.md"
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        f"Path({path!r}).write_text('release notes', encoding='utf-8')\n"
        "turn(session, 'STATUS: done')\n",
    )
    brief = VALID_BRIEF.replace("Scope: `src/a.txt` `src/b.txt`", f"Scope: `{path}`").replace(
        "test -f src/a.txt", f"test -f '{path}'"
    )
    answered = ask(hd_env, "w1", brief)
    assert "--- scope: 1 changed, 0 outside Scope" in answered.output
    assert "exit=0" in answered.output
    assert hd_env.prompt_calls() == 1


def test_brief_gate_r1_raw(hd_env: HdEnv) -> None:
    """run_case brief_gate_r1_raw (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = write_brief(
        hd_env,
        "raw-brief.md",
        "Brief: raw\nRename the field in src/a.txt and report.\n",
    )
    rejected = hd_env.hd("ask", "w1", reference)
    assert rejected.returncode != 0
    assert "missing section(s) on their own line:" in rejected.output
    assert "Brief: raw" not in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r3_followup(hd_env: HdEnv) -> None:
    """run_case brief_gate_r3_followup (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    ask(hd_env, "w1", write_brief(hd_env, "valid-brief.md", VALID_BRIEF))
    assert hd_env.prompt_calls() == 1
    ask(hd_env, "w1", write_brief(hd_env, "followup.md", "Decision: (a).\n"))
    assert hd_env.prompt_calls() == 2


def test_brief_gate_r3_scout(hd_env: HdEnv) -> None:
    """run_case brief_gate_r3_scout (test_brief_gate.sh)."""
    spawn(hd_env, "sc", "scout")
    done_hook(hd_env)
    answered = ask(
        hd_env, "sc", write_brief(hd_env, "scout-brief.md", "Goal: map the auth flow.\n")
    )
    assert answered.returncode == 0
    assert hd_env.prompt_calls() == 1


def test_brief_gate_readonly_check_rejected(hd_env: HdEnv) -> None:
    """run_case brief_gate_readonly_check_rejected (test_brief_gate.sh)."""
    spawn(hd_env, "sc", "scout")
    spawn(hd_env, "rev", "reviewer")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"researcher": {"pi_extensions": ["/tmp/web.ts"]}},
        }
    )
    researcher = hd_env.hd("spawn", "res", "researcher")
    assert researcher.returncode == 0, researcher.output
    scout = write_brief(
        hd_env, "scout-with-check.md", "Check: no execution required for source recon.\n"
    )
    reviewer = write_brief(hd_env, "reviewer-with-check.md", "Check: `true`\n")
    research = write_brief(hd_env, "researcher-with-check.md", "Check:   \n")
    for name, role, reference in (
        ("sc", "scout", scout),
        ("rev", "reviewer", reviewer),
        ("res", "researcher", research),
    ):
        rejected = hd_env.hd("ask", name, reference)
        assert rejected.returncode != 0
        assert (
            f"Check: is not allowed for read-only role {role}; remove Check: from the brief"
        ) in rejected.output
        assert hd_env.prompt_calls() == 0
        assert hd_env.state_entries(f"{name}-*.brief") == []
    narrow = hd_env.path_without("timeout", "gtimeout")
    assert shutil.which("timeout", path=narrow) is None
    assert shutil.which("gtimeout", path=narrow) is None
    rejected = hd_env.hd("ask", "sc", scout, env={"PATH": narrow})
    assert rejected.returncode != 0
    assert "Check: is not allowed for read-only role scout; remove Check: from the brief" in (
        rejected.output
    )
    assert "Check needs timeout or gtimeout" not in rejected.output
    assert hd_env.prompt_calls() == 0
    done_hook(hd_env)
    sidekick = hd_env.hd(
        "ask", "sk", "Do check.\nCheck: verify login returns 200\n", env={"PATH": narrow}
    )
    assert sidekick.returncode == 0, sidekick.output
    assert "--- check:" not in sidekick.output
    assert "Check needs timeout or gtimeout" not in sidekick.output
    assert state(hd_env, "sk.role").exists()
    assert not hd_env.has_state("sk.check-exit")
    assert hd_env.prompt_calls() == 1


def test_brief_gate_advisor_check_rejected(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    spawn(hd_env, "adv", "advisor")
    rejected = hd_env.hd("ask", "adv", "Check: `true`")
    assert rejected.returncode != 0
    assert (
        "Check: is not allowed for read-only role advisor; remove Check: from the brief"
    ) in rejected.output
    assert hd_env.prompt_calls() == 0
    assert hd_env.state_entries("adv-*.brief") == []


def test_brief_gate_advisor_check_followup(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    spawn(hd_env, "adv", "advisor")
    done_hook(hd_env)
    ask(hd_env, "adv", "Map the fork.")
    assert hd_env.prompt_calls() == 1
    follow = hd_env.hd("ask", "adv", "Follow-up.\nCheck: `true`")
    assert follow.returncode != 0
    assert (
        "Check: is not allowed for read-only role advisor; remove Check: from the brief"
    ) in follow.output
    assert hd_env.prompt_calls() == 1
    assert hd_env.state_entries("adv-02.brief") == []


def test_brief_gate_readonly_check_followup(hd_env: HdEnv) -> None:
    """run_case brief_gate_readonly_check_followup (test_brief_gate.sh)."""
    spawn(hd_env, "sc", "scout")
    spawn(hd_env, "rev", "reviewer")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"researcher": {"pi_extensions": ["/tmp/web.ts"]}},
        }
    )
    researcher = hd_env.hd("spawn", "res", "researcher")
    assert researcher.returncode == 0, researcher.output
    done_hook(hd_env)
    for name in ("sc", "rev", "res"):
        ask(hd_env, name, "Map auth.")
    assert hd_env.prompt_calls() == 3
    for name, role in (("sc", "scout"), ("rev", "reviewer"), ("res", "researcher")):
        follow = hd_env.hd("ask", name, "Follow-up.\nCheck: `true`")
        assert follow.returncode != 0
        assert (
            f"Check: is not allowed for read-only role {role}; remove Check: from the brief"
        ) in follow.output
        assert hd_env.prompt_calls() == 3
    reference = write_brief(
        hd_env, "followup-with-check.md", "Follow-up from a file.\n\nCheck: `true`\n"
    )
    rejected = hd_env.hd("ask", "sc", reference)
    assert rejected.returncode != 0
    assert "Check: is not allowed for read-only role scout; remove Check: from the brief" in (
        rejected.output
    )
    assert hd_env.prompt_calls() == 3
    assert hd_env.state_entries("*-02.brief") == []


def test_brief_gate_readonly_check_allowed(hd_env: HdEnv) -> None:
    """run_case brief_gate_readonly_check_allowed (test_brief_gate.sh)."""
    spawn(hd_env, "sc", "scout")
    spawn(hd_env, "rev", "reviewer")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"researcher": {"pi_extensions": ["/tmp/web.ts"]}},
        }
    )
    researcher = hd_env.hd("spawn", "res", "researcher")
    assert researcher.returncode == 0, researcher.output
    spawn(hd_env, "w1")
    spawn(hd_env, "sk", "sidekick")
    done_hook(hd_env)
    scout = ask(hd_env, "sc", "Mention Check: inline only.")
    assert "STATUS: done" in scout.output
    assert hd_env.prompt_calls() == 1
    assert "STATUS: done" in ask(hd_env, "rev", "Review the change.\nScope: `src/b.txt`").output
    assert "STATUS: done" in ask(hd_env, "res", "Research the topic.").output
    reference = emit_brief(hd_env, "worker-brief.md", check="Check: `test -f src/a.txt`")
    assert "STATUS: done" in ask(hd_env, "w1", reference).output
    sidekick = write_brief(
        hd_env, "sidekick-check.md", "Do sidekick work.\n\nCheck: `test -f src/a.txt`\n"
    )
    assert "STATUS: done" in ask(hd_env, "sk", sidekick).output


def test_brief_gate_r4_one_line_arrows(hd_env: HdEnv) -> None:
    """run_case brief_gate_r4_one_line_arrows (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = write_brief(
        hd_env,
        "crammed-arrows.md",
        "Goal: add two observable behaviors.\n"
        "Context:\n- `src/a.txt` holds the input.\n"
        "Decisions:\n- D1: keep the change small.\n"
        "Requirements:\n"
        "- R1: the first behavior is observable.\n"
        "- R2: the second behavior is observable.\n"
        "Acceptance: a -> b; c -> d\n"
        "Scope: `src/a.txt`\n"
        "Check: `true`\n",
    )
    rejected = hd_env.hd("ask", "w1", reference)
    assert rejected.returncode != 0
    assert (
        'Acceptance needs at least 2 "input → expected" case line(s) (one per line), found 1'
    ) in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r4_red_green(hd_env: HdEnv) -> None:
    """run_case brief_gate_r4_red_green (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    template = (
        "Goal: add one observable behavior.\n"
        "Context:\n- `src/a.txt` holds the input.\n"
        "Decisions:\n- D1: keep the change small.\n"
        "Requirements:\n- R1: the behavior is observable.\n"
        "Acceptance:\n- Run TDD {case}\n"
        "Scope: `src/a.txt`\n"
        "Check: `true`\n"
    )
    for name, case in (("red-green-only.md", "red → green"), ("red-green-dash.md", "red -> green")):
        rejected = hd_env.hd("ask", "w1", write_brief(hd_env, name, template.format(case=case)))
        assert rejected.returncode != 0
        assert (
            'Acceptance needs at least 1 "input → expected" case line(s) (one per line), found 0'
        ) in rejected.output
        assert hd_env.prompt_calls() == 0


def test_brief_gate_r2_sections(hd_env: HdEnv) -> None:
    """run_case brief_gate_r2_sections (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = emit_brief(
        hd_env,
        "missing-sections.md",
        removes="",
        traps="",
        acceptance="Acceptance:\n- R1: input-a → expected-a\n- R2: input-b → expected-b",
        check="Check: `true`",
    )
    rejected = hd_env.hd("ask", "w1", reference)
    assert rejected.returncode != 0
    assert "missing section(s) on their own line: Removes, Traps" in rejected.output
    assert 'Acceptance needs a non-empty "Seam:" line' in rejected.output
    assert "Check must run a real verification command (rejected stub: true)" in rejected.output
    assert hd_env.prompt_calls() == 0

    empty = emit_brief(hd_env, "empty-sections.md", removes="Removes:", traps="Traps:")
    rejected = hd_env.hd("ask", "w1", empty)
    assert rejected.returncode != 0
    assert "empty section(s): Removes, Traps" in rejected.output
    assert hd_env.prompt_calls() == 0

    blank = emit_brief(hd_env, "blank-traps.md", traps="Traps:\n   ")
    rejected = hd_env.hd("ask", "w1", blank)
    assert rejected.returncode != 0
    assert "empty section(s): Traps" in rejected.output
    assert hd_env.prompt_calls() == 0

    valid = write_brief(hd_env, "valid-brief.md", VALID_BRIEF)
    assert "STATUS: done" in ask(hd_env, "w1", valid).output


def test_brief_gate_r3_seam_missing(hd_env: HdEnv) -> None:
    """run_case brief_gate_r3_seam_missing (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    missing = emit_brief(
        hd_env,
        "no-seam.md",
        acceptance="Acceptance:\n- R1: input-a → expected-a\n- R2: input-b → expected-b",
    )
    rejected = hd_env.hd("ask", "w1", missing)
    assert rejected.returncode != 0
    assert 'Acceptance needs a non-empty "Seam:" line' in rejected.output
    assert hd_env.prompt_calls() == 0

    empty = emit_brief(
        hd_env,
        "empty-seam.md",
        acceptance=(
            "Acceptance:\n- Seam:   \n- R1: input-a → expected-a\n- R2: input-b → expected-b"
        ),
    )
    rejected = hd_env.hd("ask", "w1", empty)
    assert rejected.returncode != 0
    assert 'Acceptance needs a non-empty "Seam:" line' in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r3_seam_dash(hd_env: HdEnv) -> None:
    """run_case brief_gate_r3_seam_dash (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = emit_brief(
        hd_env,
        "dash-seam.md",
        acceptance=(
            "Acceptance:\n- Seam: the command under test."
            "\n- R1: input-a → expected-a\n- R2: input-b → expected-b"
        ),
    )
    answered = ask(hd_env, "w1", reference)
    assert "STATUS: done" in answered.output


def test_brief_gate_r3_seam_plain(hd_env: HdEnv) -> None:
    """run_case brief_gate_r3_seam_plain (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = emit_brief(
        hd_env,
        "plain-seam.md",
        acceptance=(
            "Acceptance:\nSeam: the command under test."
            "\n- R1: input-a → expected-a\n- R2: input-b → expected-b"
        ),
    )
    answered = ask(hd_env, "w1", reference)
    assert "STATUS: done" in answered.output


def test_brief_gate_r4_coverage(hd_env: HdEnv) -> None:
    """run_case brief_gate_r4_coverage (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    duplicate = emit_brief(
        hd_env,
        "red-green-missing.md",
        acceptance="Acceptance:\n- Seam: cli\n- R1: a → b\n- R1: c → d\n- R2: run red → green",
    )
    rejected = hd_env.hd("ask", "w1", duplicate)
    assert rejected.returncode != 0
    assert 'Acceptance missing "input → expected" case line(s) for: R2' in rejected.output
    assert "Acceptance needs at least 2" not in rejected.output
    assert hd_env.prompt_calls() == 0

    prose = emit_brief(
        hd_env,
        "prose-missing.md",
        acceptance="Acceptance:\n- Seam: cli\n- R1: a → b\n- R1: c → d\n- R2: check it",
    )
    rejected = hd_env.hd("ask", "w1", prose)
    assert rejected.returncode != 0
    assert 'Acceptance missing "input → expected" case line(s) for: R2' in rejected.output
    assert hd_env.prompt_calls() == 0

    collision = emit_brief(
        hd_env,
        "token-collision.md",
        requirements=(
            "Requirements:\n- R1: the first behavior is observable."
            "\n- R10: the tenth behavior is observable."
        ),
        acceptance="Acceptance:\n- Seam: cli\n- R10: x → y",
    )
    rejected = hd_env.hd("ask", "w1", collision)
    assert rejected.returncode != 0
    assert 'Acceptance missing "input → expected" case line(s) for: R1' in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r5_stubs(hd_env: HdEnv) -> None:
    """run_case brief_gate_r5_stubs (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    for stub in ("true", ":", "git diff --check", "npx jest --listTests"):
        reference = emit_brief(hd_env, "check-stub.md", check=f"Check: `{stub}`")
        rejected = hd_env.hd("ask", "w1", reference)
        assert rejected.returncode != 0
        assert f"Check must run a real verification command (rejected stub: {stub})" in (
            rejected.output
        )
        assert hd_env.prompt_calls() == 0
    empty = emit_brief(hd_env, "check-empty.md", check="Check: ")
    rejected = hd_env.hd("ask", "w1", empty)
    assert rejected.returncode != 0
    assert "Check command cannot be empty" in rejected.output
    assert hd_env.prompt_calls() == 0


def test_brief_gate_r5_real_check(hd_env: HdEnv) -> None:
    """run_case brief_gate_r5_real_check (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = emit_brief(hd_env, "real-check.md", check="Check: `test -f src/a.txt`")
    assert "STATUS: done" in ask(hd_env, "w1", reference).output


def test_brief_gate_r5_chained_check(hd_env: HdEnv) -> None:
    """run_case brief_gate_r5_chained_check (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    reference = emit_brief(
        hd_env, "chained-check.md", check="Check: `git diff --check && test -f src/a.txt`"
    )
    assert "STATUS: done" in ask(hd_env, "w1", reference).output


def test_brief_gate_r6_docs(hd_env: HdEnv) -> None:
    """run_case brief_gate_r6_docs (test_brief_gate.sh).

    The sibling ``skills/brief/SKILL.md`` half of the legacy case lives in
    ``tests/test_cross_skill.py::test_brief_skill_docs_contract`` so this
    directory never reaches outside the skill (issue #27 R3).
    """
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "Brief: raw" not in skill
    assert "Removes:" in skill
    assert "Traps:" in skill
    assert "Seam:" in skill


def test_brief_gate_r1_retry_still_seq1(hd_env: HdEnv) -> None:
    """run_case brief_gate_r1_retry_still_seq1 (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    shorthand = write_brief(hd_env, "shorthand-brief.md", SHORTHAND_BRIEF)
    rejected = hd_env.hd("ask", "w1", shorthand)
    assert rejected.returncode != 0
    assert hd_env.prompt_calls() == 0
    again = hd_env.hd("ask", "w1", shorthand)
    assert again.returncode != 0
    assert 'Acceptance needs at least 3 "input → expected" case line(s)' in again.output
    assert hd_env.prompt_calls() == 0
    valid = write_brief(hd_env, "valid-brief.md", VALID_BRIEF)
    assert ask(hd_env, "w1", valid).returncode == 0
    assert hd_env.prompt_calls() == 1
    assert hd_env.state_entries("w1-01.brief")


def test_brief_gate_respawn_clears_stale_state(hd_env: HdEnv) -> None:
    """run_case brief_gate_respawn_clears_stale_state (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if target.startswith('w1-'):\n"
        "    sys.stdout.write('timeout waiting\\n')\n"
        "    raise SystemExit(1)\n"
        "turn(session, 'STATUS: done')\n",
    )
    timed_out = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: still_working" in timed_out.output
    assert state(hd_env, "w1.ask-start").exists()
    no_state(hd_env, "w1.ask-end")

    respawned = hd_env.hd("spawn", "w1", "worker")
    assert respawned.returncode == 0, respawned.output
    assert state(hd_env, "w1.ask-end").exists()
    no_state(hd_env, "w1.brief-validated")
    assert ask(hd_env, "w2", "Do the work.").returncode == 0


def test_brief_gate_fresh_spawn_reruns_gate(hd_env: HdEnv) -> None:
    """run_case brief_gate_fresh_spawn_reruns_gate (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    valid = write_brief(hd_env, "valid-brief.md", VALID_BRIEF)
    assert ask(hd_env, "w1", valid).returncode == 0
    assert state(hd_env, "w1.brief-validated").exists()

    respawned = hd_env.hd("spawn", "w1", "worker")
    assert respawned.returncode == 0, respawned.output
    follow = write_brief(hd_env, "followup.md", "Decision: (a).\n")
    rejected = hd_env.hd("ask", "w1", follow)
    assert rejected.returncode != 0
    assert "missing section(s) on their own line:" in rejected.output
    assert hd_env.prompt_calls() == 1


def test_brief_gate_resume_keeps_gate_state(hd_env: HdEnv) -> None:
    """run_case brief_gate_resume_keeps_gate_state (test_brief_gate.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    valid = write_brief(hd_env, "valid-brief.md", VALID_BRIEF)
    assert ask(hd_env, "w1", valid).returncode == 0
    assert hd_env.hd("stop", "w1").returncode == 0
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert state(hd_env, "w1.brief-validated").exists()
    follow = write_brief(hd_env, "followup.md", "Decision: (a).\n")
    assert ask(hd_env, "w1", follow).returncode == 0
    assert hd_env.prompt_calls() == 2


# --- test_review_gate.sh (skill-local cases) -------------------------------


def review_models(env: HdEnv) -> None:
    (env.fake / "pi-models").write_text("prov m1\nprov m2\n", encoding="utf-8")
    env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {"role": "reviewer", "model": "prov/m1"},
                "review-b": {"role": "reviewer", "model": "prov/m2"},
            },
        }
    )


def review_done(env: HdEnv) -> None:
    done_hook(env, "No findings.\nSTATUS: done")


def test_review_allows_different_models_same_head(hd_env: HdEnv) -> None:
    """run_case review_allows_different_models_same_head (test_review_gate.sh)."""
    review_models(hd_env)
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    spawn(hd_env, "rvb", "review-b")
    assert "STATUS: done" in ask(hd_env, "rva", "Review HEAD.").output
    assert "STATUS: done" in ask(hd_env, "rvb", "Review HEAD.").output


def test_review_blocks_duplicate_model_same_head(hd_env: HdEnv) -> None:
    """run_case review_blocks_duplicate_model_same_head_until_env_override
    (test_review_gate.sh)."""
    review_models(hd_env)
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    assert hd_env.hd("spawn", "rvc", "review-a").returncode == 0
    assert ask(hd_env, "rva", "Review HEAD.").returncode == 0

    refused = hd_env.hd("ask", "rvc", "Duplicate review of HEAD.")
    assert refused.returncode == 1
    assert "model prov/m1 already reviewed" in refused.output
    assert "--force" not in refused.output
    assert "HD_FORCE_REVIEW" not in refused.output

    forced = hd_env.hd("ask", "rvc", "Duplicate review of HEAD.", "--force")
    assert forced.returncode == 2
    assert "--force" not in forced.output

    overridden = hd_env.hd(
        "ask", "rvc", "Env-overridden duplicate review.", env={"HD_FORCE_REVIEW": "1"}
    )
    assert overridden.returncode == 1
    assert "model prov/m1 already reviewed" in overridden.output


def test_review_blocks_third_round_on_same_branch(hd_env: HdEnv) -> None:
    """run_case review_blocks_third_round_on_same_branch_until_env_override
    (test_review_gate.sh)."""
    review_models(hd_env)
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    assert ask(hd_env, "rva", "Round 1 review.").returncode == 0

    (hd_env.repo / "src" / "a.txt").write_text("base\nfix1\n", encoding="utf-8")
    commit(hd_env, "src/a.txt", message="fix1")
    assert ask(hd_env, "rva", "Round 2 re-review.").returncode == 0

    (hd_env.repo / "src" / "a.txt").write_text("base\nfix1\nfix2\n", encoding="utf-8")
    commit(hd_env, "src/a.txt", message="fix2")
    refused = hd_env.hd("ask", "rva", "Round 3 review.")
    assert refused.returncode == 1
    assert "already has 2 review rounds" in refused.output
    assert "--force" not in refused.output
    assert "HD_FORCE_REVIEW" not in refused.output

    overridden = hd_env.hd(
        "ask", "rva", "Env-overridden round 3 review.", env={"HD_FORCE_REVIEW": "1"}
    )
    assert overridden.returncode == 1
    assert "already has 2 review rounds" in overridden.output


def test_review_allows_one_reviewer_per_re_review_round(hd_env: HdEnv) -> None:
    """run_case review_allows_one_reviewer_per_re_review_round (test_review_gate.sh)."""
    review_models(hd_env)
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    spawn(hd_env, "rvb", "review-b")
    assert ask(hd_env, "rva", "Round 1 by rva.").returncode == 0
    assert ask(hd_env, "rvb", "Round 1 by rvb.").returncode == 0

    (hd_env.repo / "src" / "a.txt").write_text("base\nfix1\n", encoding="utf-8")
    commit(hd_env, "src/a.txt", message="fix1")
    assert ask(hd_env, "rva", "Round 2 re-review by rva.").returncode == 0

    refused = hd_env.hd("ask", "rvb", "Round 2 second reviewer.")
    assert refused.returncode == 1
    assert "re-review" in refused.output
    assert "rva" in refused.output
    assert "--force" not in refused.output
    assert "HD_FORCE_REVIEW" not in refused.output

    overridden = hd_env.hd(
        "ask", "rvb", "Env-overridden second reviewer.", env={"HD_FORCE_REVIEW": "1"}
    )
    assert overridden.returncode == 1
    assert "re-review" in overridden.output
    assert "rva" in overridden.output


def test_review_re_review_follow_up_after_needs_decision(hd_env: HdEnv) -> None:
    """run_case review_re_review_follow_up_after_needs_decision (test_review_gate.sh)."""
    review_models(hd_env)
    spawn(hd_env, "rva", "review-a")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "if attempt == 2:\n"
        "    turn(session, 'Need a decision.\\nSTATUS: needs_decision')\n"
        "else:\n"
        "    turn(session, 'No findings.\\nSTATUS: done')\n",
    )
    assert ask(hd_env, "rva", "Round 1 review.").returncode == 0

    (hd_env.repo / "src" / "a.txt").write_text("base\nfix1\n", encoding="utf-8")
    commit(hd_env, "src/a.txt", message="fix1")
    second = ask(hd_env, "rva", "Round 2 re-review.")
    assert "STATUS: needs_decision" in second.output
    follow = ask(hd_env, "rva", "Round 2 follow-up answer.")
    assert "STATUS: done" in follow.output


def test_review_retry_after_needs_decision_not_blocked(hd_env: HdEnv) -> None:
    """run_case review_retry_after_needs_decision_not_blocked (test_review_gate.sh)."""
    review_models(hd_env)
    spawn(hd_env, "rva", "review-a")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "if attempt == 1:\n"
        "    turn(session, 'Need spec clarification.\\nSTATUS: needs_decision')\n"
        "else:\n"
        "    turn(session, 'No findings.\\nSTATUS: done')\n",
    )
    first = ask(hd_env, "rva", "Review HEAD.")
    assert "STATUS: needs_decision" in first.output
    follow = ask(hd_env, "rva", "Clarification: option A.")
    assert "STATUS: done" in follow.output


def test_review_fallback_credits_replacement_model(hd_env: HdEnv) -> None:
    """run_case review_fallback_credits_replacement_model (test_review_gate.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {
                    "role": "reviewer",
                    "model": "prov/m1",
                    "fallback": [{"model": "prov/m2"}],
                },
                "review-a-plain": {"role": "reviewer", "model": "prov/m1"},
                "review-b": {"role": "reviewer", "model": "prov/m2"},
            },
        }
    )
    spawn(hd_env, "rva", "review-a")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "counter = fake / 'attempt.count'\n"
        "value = int(counter.read_text(encoding='utf-8')) if counter.is_file() else 0\n"
        "value += 1\n"
        "counter.write_text(str(value), encoding='utf-8')\n"
        "if value <= 2:\n"
        "    turn(session, '', 'error', 'HTTP 429 rate limit')\n"
        "else:\n"
        "    write_payload(target)\n"
        "    turn(session, 'No findings.\\nSTATUS: done')\n",
    )
    first = ask(hd_env, "rva", "Review HEAD.")
    assert "fallback: prov/m1 → prov/m2" in first.output
    assert "STATUS: done" in first.output

    spawn(hd_env, "rvb", "review-b")
    duplicate = hd_env.hd("ask", "rvb", "Duplicate replacement model.")
    assert duplicate.returncode == 1
    assert "model prov/m2 already reviewed" in duplicate.output

    spawn(hd_env, "rva2", "review-a-plain")
    retry = ask(hd_env, "rva2", "Retry original failed model.")
    assert "STATUS: done" in retry.output


def test_review_persists_across_lead_panes(hd_env: HdEnv) -> None:
    """run_case review_persists_across_lead_panes (test_review_gate.sh)."""
    review_models(hd_env)
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    assert ask(hd_env, "rva", "Review HEAD in pane 0.").returncode == 0

    second = hd_env.hd("spawn", "rva", "review-a", env={"HERDR_PANE_ID": "test:p1"})
    assert second.returncode == 0, second.output
    duplicate = hd_env.hd(
        "ask", "rva", "Duplicate review from pane 1.", env={"HERDR_PANE_ID": "test:p1"}
    )
    assert duplicate.returncode == 1
    assert "model prov/m1 already reviewed" in duplicate.output


def test_review_prose_status_done_with_needs_decision(hd_env: HdEnv) -> None:
    """run_case review_prose_status_done_with_needs_decision (test_review_gate.sh)."""
    review_models(hd_env)
    spawn(hd_env, "rva", "review-a")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "if attempt == 1:\n"
        "    turn(session, 'I cannot emit STATUS: done until you answer.'\n"
        "        '\\nSTATUS: needs_decision')\n"
        "else:\n"
        "    turn(session, 'No findings.\\nSTATUS: done')\n",
    )
    first = ask(hd_env, "rva", "Review HEAD.")
    assert "STATUS: needs_decision" in first.output
    follow = ask(hd_env, "rva", "Answer.")
    assert "STATUS: done" in follow.output


def test_review_missing_output_file_not_counted(hd_env: HdEnv) -> None:
    """run_case review_missing_output_file_not_counted (test_review_gate.sh)."""
    review_models(hd_env)
    spawn(hd_env, "rva", "review-a")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt != 1:\n"
        "    write_payload(target)\n"
        "turn(session, 'No findings.\\nSTATUS: done')\n",
    )
    assert ask(hd_env, "rva", "Review HEAD without writing output.").returncode == 0
    retry = ask(hd_env, "rva", "Retry and write OUTPUT_FILE.")
    assert "STATUS: done" in retry.output
    blocked = hd_env.hd("ask", "rva", "Third ask should now be blocked.")
    assert blocked.returncode == 1
    assert "model prov/m1 already reviewed" in blocked.output


def test_review_thinking_suffix_same_model(hd_env: HdEnv) -> None:
    """run_case review_thinking_suffix_same_model (test_review_gate.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {"role": "reviewer", "model": "prov/m1"},
                "review-a-high": {"role": "reviewer", "model": "prov/m1:high"},
            },
        }
    )
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    assert ask(hd_env, "rva", "Review HEAD.").returncode == 0
    spawn(hd_env, "rvah", "review-a-high")
    duplicate = hd_env.hd("ask", "rvah", "Review HEAD with thinking suffix.")
    assert duplicate.returncode == 1
    assert "model prov/m1 already reviewed" in duplicate.output


# --- test_errors.sh --------------------------------------------------------


def test_errors_prompt_timeout(hd_env: HdEnv) -> None:
    """run_case errors_prompt_timeout (test_errors.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: still_working" in answered.output


def usage_hook(env: HdEnv) -> None:
    env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'partial')\n"
        "name = state_file(f'{target.rsplit(\"-\", 1)[0]}.ask-start')\n"
        "name.write_text(str(int(time.time()) - 125) + '\\n', encoding='utf-8')\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )


def test_errors_still_working_ask_diagnostics(hd_env: HdEnv) -> None:
    """run_case errors_still_working_ask_diagnostics (test_errors.sh)."""
    spawn(hd_env, "w1")
    usage_hook(hd_env)
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: still_working" in answered.output
    assert re.search(r"ctx=3k elapsed=2m[0-9]+s", answered.output)
    lines = answered.output.splitlines()
    status = lines.index("STATUS: still_working")
    assert re.fullmatch(r"ctx=3k elapsed=2m[0-9]+s", lines[status + 1])
    assert_after_line(
        answered.output,
        lines[status + 1],
        "w1 has not finished; continue with: hd wait w1",
        "diagnostics",
    )


def test_errors_still_working_wait_diagnostics(hd_env: HdEnv) -> None:
    """run_case errors_still_working_wait_diagnostics (test_errors.sh)."""
    spawn(hd_env, "w1")
    usage_hook(hd_env)
    ask(hd_env, "w1", "Do the work.")
    hd_env.hook("on-wait", "raise SystemExit(1)\n")
    waited = hd_env.hd("wait", "w1")
    assert waited.returncode == 0, waited.output
    assert "STATUS: still_working" in waited.output
    assert re.search(r"ctx=3k elapsed=2m[0-9]+s", waited.output)
    lines = waited.output.splitlines()
    status = lines.index("STATUS: still_working")
    assert re.fullmatch(r"ctx=3k elapsed=2m[0-9]+s", lines[status + 1])
    assert "continue with: hd wait w1" not in waited.output


def test_errors_still_working_empty_diagnostics(hd_env: HdEnv) -> None:
    """run_case errors_still_working_empty_diagnostics (test_errors.sh)."""
    spawn(hd_env, "w1")
    for marker in hd_env.state_entries("w1.ask-start"):
        marker.unlink()
    hd_env.hook("on-wait", "raise SystemExit(1)\n")
    waited = hd_env.hd("wait", "w1")
    assert waited.returncode == 0, waited.output
    assert "STATUS: still_working" in waited.output
    lines = waited.output.splitlines()
    status = lines.index("STATUS: still_working")
    assert lines[status + 1] == "ctx= elapsed="
    assert "ctx=0" not in waited.output
    assert "elapsed=0s" not in waited.output


def test_errors_still_working_skill_rule(hd_env: HdEnv) -> None:
    """run_case errors_still_working_skill_rule (test_errors.sh)."""
    line = (SKILL / "SKILL.md").read_text(encoding="utf-8").splitlines()[49]
    assert "growing context" not in line
    assert "ballooning context" in line
    assert "checking `ctx`, `elapsed`" in line


def test_errors_blocked_status(hd_env: HdEnv) -> None:
    """run_case errors_blocked_status (test_errors.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "directory = Path(os.environ['FAKE_DIR']) / 'agents' / target\n"
        "directory.mkdir(parents=True, exist_ok=True)\n"
        "(directory / 'status').write_text('blocked', encoding='utf-8')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: blocked_ui" in answered.output
    assert "SCREEN TAIL" in answered.output


def test_errors_provider_error_retry(hd_env: HdEnv) -> None:
    """run_case errors_provider_error_retry (test_errors.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 1:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: done" in answered.output
    assert hd_env.prompt_calls() == 2
    assert "provider error (overloaded)" in hd_env.agent_prompt_text()


def test_errors_provider_error_twice(hd_env: HdEnv) -> None:
    """run_case errors_provider_error_twice (test_errors.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: provider_error" in answered.output
    assert "agent=pi model=prov/m1" in answered.output
    assert hd_env.prompt_calls() == 2


def fallback_spawn(env: HdEnv) -> None:
    (env.fake / "pi-models").write_text("prov m1\nprov m2\nprov m3\n", encoding="utf-8")
    env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}]}},
        }
    )
    spawn(env, "w1")


def fallback_hook(env: HdEnv) -> None:
    env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt < 3:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )


def fallback_ask(env: HdEnv) -> Run:
    answered = ask(env, "w1", "Do the work.")
    assert "--- fallback: prov/m1 → prov/m2: overloaded" in answered.output
    assert "STATUS: done" in answered.output
    return answered


def test_errors_fallback_switch(hd_env: HdEnv) -> None:
    """run_case errors_fallback_switch (test_errors.sh)."""
    fallback_spawn(hd_env)
    fallback_hook(hd_env)
    fallback_ask(hd_env)
    directory = hd_env.single_agent_dir()
    assert "--model prov/m2" in (directory / "start.args").read_text(encoding="utf-8")
    prompt = (directory / "last-prompt").read_text(encoding="utf-8")
    assert "Do the work." in prompt
    assert "OUTPUT_FILE:" in prompt
    assert "A previous attempt at this brief ended on a provider error" in prompt
    assert hd_env.prompt_calls() == 3
    assert list(hd_env.run_dir.glob("w1.zcode-log-*")) == []


def test_errors_fallback_ls_and_journal(hd_env: HdEnv) -> None:
    """run_case errors_fallback_ls_and_journal (test_errors.sh)."""
    fallback_spawn(hd_env)
    fallback_hook(hd_env)
    fallback_ask(hd_env)
    listed = hd_env.hd("ls")
    assert listed.returncode == 0, listed.output
    line = next(line for line in listed.output.splitlines() if line.startswith("w1 "))
    assert line.endswith(" model=prov/m2")
    entry = journal_entry(hd_env)
    assert entry["models"] == ["prov/m1", "prov/m2"]
    assert entry["fallback_errors"] == ["overloaded"]


def test_errors_fallback_dispatch_error(hd_env: HdEnv) -> None:
    """run_case errors_fallback_dispatch_error (test_errors.sh)."""
    fallback_spawn(hd_env)
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt < 3:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    sys.stderr.write('provider refused the request\\n')\n"
        "    raise SystemExit(2)\n",
    )
    failed = hd_env.hd("ask", "w1", "Do the work.")
    assert failed.returncode != 0
    assert "STATUS: still_working" not in failed.output
    assert "provider refused the request" in failed.output
    assert hd_env.prompt_calls() == 3


def test_errors_journal_without_fallback_errors(hd_env: HdEnv) -> None:
    """run_case errors_journal_without_fallback_errors (test_errors.sh)."""
    spawn(hd_env, "w1")
    done_hook(hd_env)
    ask(hd_env, "w1", "Do the work.")
    assert journal_entry(hd_env)["fallback_errors"] == []


def test_errors_fallback_errors_per_switch(hd_env: HdEnv) -> None:
    """run_case errors_fallback_errors_per_switch (test_errors.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\nprov m3\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}, {"model": "prov/m3"}]}},
        }
    )
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt < 5:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    ask(hd_env, "w1", "Do the work.")
    assert journal_entry(hd_env)["fallback_errors"] == ["overloaded", "overloaded"]


def test_errors_fallback_slot_role_changed(hd_env: HdEnv) -> None:
    """run_case errors_fallback_slot_role_changed (test_errors.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "custom": {
                    "role": "worker",
                    "model": "prov/m1",
                    "fallback": [{"model": "prov/m2"}],
                }
            },
        }
    )
    spawn(hd_env, "w1", "custom")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "if attempt == 2:\n"
        "    Path(os.environ['HD_CONFIG']).write_text(\n"
        '        \'{"default":{"harness":"pi","model":"prov/m1"},\'\n'
        '        \'"slots":{"custom":{"role":"reviewer","model":"prov/m1",\'\n'
        '        \'"fallback":[{"model":"prov/m2"}]}}}\',\n'
        "        encoding='utf-8',\n"
        "    )\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: provider_error" in answered.output
    assert "fallback skipped: slot custom" in answered.output
    assert len(hd_env.calls_matching("pane", "close")) == 0
    assert state(hd_env, "w1.role").read_text(encoding="utf-8").strip() == "worker"
    assert "prov/m2" in state(hd_env, "w1.fallback").read_text(encoding="utf-8")


def test_errors_fallback_chain_exhausted(hd_env: HdEnv) -> None:
    """run_case errors_fallback_chain_exhausted (test_errors.sh)."""
    (hd_env.fake / "pi-models").write_text("prov m1\nprov m2\nprov m3\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {"worker": {"fallback": [{"model": "prov/m2"}, {"model": "prov/m3"}]}},
        }
    )
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert answered.output.count("--- fallback:") == 2
    assert "STATUS: provider_error" in answered.output
    assert "models tried: prov/m1 → prov/m2 → prov/m3" in answered.output
    assert hd_env.prompt_calls() == 6


def test_errors_fallback_absent_exhausted(hd_env: HdEnv) -> None:
    """run_case errors_fallback_absent_exhausted (test_errors.sh)."""
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = ask(hd_env, "w1", "Do the work.")
    assert "STATUS: provider_error" in answered.output
    assert "agent=pi model=prov/m1" in answered.output
    assert "models tried: prov/m1" in answered.output
    assert "--- fallback" not in answered.output
    assert hd_env.prompt_calls() == 2


def test_errors_fallback_resume(hd_env: HdEnv) -> None:
    """run_case errors_fallback_resume (test_errors.sh)."""
    fallback_spawn(hd_env)
    fallback_hook(hd_env)
    fallback_ask(hd_env)
    assert hd_env.hd("stop", "w1").returncode == 0
    resumed = hd_env.hd("resume", "w1")
    assert resumed.returncode == 0, resumed.output
    assert "--model prov/m2" in (hd_env.single_agent_dir() / "start.args").read_text(
        encoding="utf-8"
    )


def test_errors_fallback_used_up(hd_env: HdEnv) -> None:
    """run_case errors_fallback_used_up (test_errors.sh)."""
    fallback_spawn(hd_env)
    fallback_hook(hd_env)
    fallback_ask(hd_env)
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "turn(session, 'partial', 'error', 'overloaded')\n",
    )
    answered = ask(hd_env, "w1", "Do the work again.")
    assert "--- fallback" not in answered.output
    assert "STATUS: provider_error" in answered.output
    assert "models tried: prov/m2" in answered.output


def test_errors_fallback_keeps_out(hd_env: HdEnv) -> None:
    """run_case errors_fallback_keeps_out (test_errors.sh)."""
    fallback_spawn(hd_env)
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "if attempt == 1:\n"
        "    prompt = fake / 'agents' / target / 'last-prompt'\n"
        "    values = [\n"
        "        line[len('OUTPUT_FILE: '):]\n"
        "        for line in prompt.read_text(encoding='utf-8').splitlines()\n"
        "        if line.startswith('OUTPUT_FILE: ')\n"
        "    ]\n"
        "    (fake / 'out-before').write_text(values[-1], encoding='utf-8')\n"
        "if attempt < 3:\n"
        "    turn(session, 'partial', 'error', 'overloaded')\n"
        "else:\n"
        "    turn(session, 'fixed\\nSTATUS: done')\n",
    )
    fallback_ask(hd_env)
    out_before = (hd_env.fake / "out-before").read_text(encoding="utf-8")
    assert state(hd_env, "w1.out").read_text(encoding="utf-8").strip() == out_before
    prompt = (hd_env.single_agent_dir() / "last-prompt").read_text(encoding="utf-8")
    values = [
        line[len("OUTPUT_FILE: ") :]
        for line in prompt.splitlines()
        if line.startswith("OUTPUT_FILE: ")
    ]
    assert values[-1] == out_before


# --- test_wait_batch.sh ----------------------------------------------------


def waiting_hook(env: HdEnv, *, done_status: bool = True) -> None:
    env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "turn(session, 'from ' + target + '\\nSTATUS: done')\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )


def test_wait_batch_two_agents_parallel_and_delimited(hd_env: HdEnv) -> None:
    """run_case wait_batch_two_agents_parallel_and_delimited (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    waiting_hook(hd_env)
    assert "STATUS: still_working" in ask(hd_env, "s1", "Check file 1.").output
    assert "STATUS: still_working" in ask(hd_env, "s2", "Check file 2.").output
    hd_env.hook(
        "on-wait",
        "target = sys.argv[1]\n"
        "trace = Path(os.environ['FAKE_DIR']) / 'wait.trace'\n"
        "with trace.open('a', encoding='utf-8') as handle:\n"
        "    handle.write(f'start {target}\\n')\n"
        "deadline = time.monotonic() + 10\n"
        "while time.monotonic() < deadline:\n"
        "    starts = [\n"
        "        line\n"
        "        for line in trace.read_text(encoding='utf-8').splitlines()\n"
        "        if line.startswith('start ')\n"
        "    ]\n"
        "    if len(starts) >= 2:\n"
        "        break\n"
        "    time.sleep(0.01)\n"
        "with trace.open('a', encoding='utf-8') as handle:\n"
        "    handle.write(f'end {target}\\n')\n",
    )
    waited = hd_env.hd("wait", "s1", "s2", "--timeout", "30000")
    assert waited.returncode == 0, waited.output
    assert "=== s1 ===" in waited.output
    assert "=== s2 ===" in waited.output
    assert "from s1-" in waited.output
    assert "from s2-" in waited.output
    trace = (hd_env.fake / "wait.trace").read_text(encoding="utf-8").splitlines()
    assert "start s1-" in trace[0] or "start s2-" in trace[0]
    assert "start s1-" in trace[1] or "start s2-" in trace[1]
    assert len((hd_env.run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 2


def test_wait_batch_mixed_done_and_still_working(hd_env: HdEnv) -> None:
    """run_case wait_batch_mixed_done_and_still_working (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    waiting_hook(hd_env)
    ask(hd_env, "s1", "Check 1.")
    ask(hd_env, "s2", "Check 2.")
    hd_env.hook(
        "on-wait",
        "target = sys.argv[1]\n"
        "if target.startswith('s1-'):\n"
        "    raise SystemExit(0)\n"
        "raise SystemExit(1)\n",
    )
    waited = hd_env.hd("wait", "--timeout", "30000", "s1", "s2")
    assert waited.returncode == 0, waited.output
    assert "=== s1 ===" in waited.output
    assert "STATUS: done" in waited.output
    assert "=== s2 ===" in waited.output
    assert "STATUS: still_working" in waited.output


def test_wait_single_unchanged_no_header(hd_env: HdEnv) -> None:
    """run_case wait_single_unchanged_no_header (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "scout")
    waiting_hook(hd_env)
    ask(hd_env, "s1", "Check 1.")
    waited = hd_env.hd("wait", "s1")
    assert waited.returncode == 0, waited.output
    assert "from s1-" in waited.output
    assert "=== s1 ===" not in waited.output


def test_wait_batch_rejects_duplicate_name(hd_env: HdEnv) -> None:
    """run_case wait_batch_rejects_duplicate_name (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "scout")
    rejected = hd_env.hd("wait", "s1", "s1")
    assert rejected.returncode == 1
    assert "duplicate agent name in wait: s1" in rejected.output


def test_wait_batch_sequential_finish(hd_env: HdEnv) -> None:
    """run_case wait_batch_sequential_finish (test_wait_batch.sh)."""
    assert hd_env.hd("wt", "create", "feat-a").returncode == 0
    assert hd_env.hd("wt", "create", "feat-b").returncode == 0
    spawn(hd_env, "s1", "worker", "--wt", "feat-a")
    spawn(hd_env, "s2", "worker", "--wt", "feat-b")
    waiting_hook(hd_env)
    trace = hd_env.fake / "finish.trace"
    first = (
        'Check 1.\nCheck: `printf "start s1\\n" >> "'
        + str(trace)
        + '"; sleep 0.2; printf "end s1\\n" >> "'
        + str(trace)
        + '"`'
    )
    second = (
        'Check 2.\nCheck: `printf "start s2\\n" >> "'
        + str(trace)
        + '"; sleep 0.2; printf "end s2\\n" >> "'
        + str(trace)
        + '"`'
    )
    assert ask(hd_env, "s1", first).returncode == 0
    assert ask(hd_env, "s2", second).returncode == 0
    waited = hd_env.hd("wait", "s1", "s2", "--timeout", "30000")
    assert waited.returncode == 0, waited.output
    assert trace.read_text(encoding="utf-8") == "start s1\nend s1\nstart s2\nend s2\n"


def test_wait_no_double_settle_after_ask_end(hd_env: HdEnv) -> None:
    """run_case wait_no_double_settle_after_ask_end (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "worker")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "turn(session, 'done once\\nSTATUS: done')\n",
    )
    counter = hd_env.fake / "check.count"
    brief = 'Check once.\nCheck: `printf "ran\\n" >> "' + str(counter) + '"`'
    assert ask(hd_env, "s1", brief).returncode == 0
    assert counter.read_text(encoding="utf-8").splitlines() == ["ran"]
    journal = hd_env.run_root / "journal.jsonl"
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 1
    waited = hd_env.hd("wait", "s1")
    assert waited.returncode == 0, waited.output
    assert "done once" in waited.output
    assert counter.read_text(encoding="utf-8").splitlines() == ["ran"]
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 1


def test_wait_batch_broken_session_preserves_error(hd_env: HdEnv) -> None:
    """run_case wait_batch_broken_session_preserves_error (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "if target.startswith('s1-'):\n"
        "    with open(session, 'a', encoding='utf-8') as handle:\n"
        "        handle.write('{broken json\\n')\n"
        "else:\n"
        "    turn(session, 'healthy s2\\nSTATUS: done')\n"
        "sys.stdout.write('timeout waiting\\n')\n"
        "raise SystemExit(1)\n",
    )
    ask(hd_env, "s1", "Broken session.")
    ask(hd_env, "s2", "Healthy session.")
    waited = hd_env.hd("wait", "s1", "s2", "--timeout", "30000")
    assert waited.returncode != 0
    assert "=== s1 ===" in waited.output
    assert "=== s2 ===" in waited.output
    assert "healthy s2" in waited.output


def test_no_wait_asks_then_batch_wait(hd_env: HdEnv) -> None:
    """run_case no_wait_asks_then_batch_wait (test_wait_batch.sh)."""
    spawn(hd_env, "s1", "sidekick")
    spawn(hd_env, "s2", "sidekick")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(target)\n"
        "turn(session, 'from ' + target + '\\nSTATUS: done')\n",
    )
    first = hd_env.hd("ask", "s1", "Q1\nCheck: `true`", "--no-wait")
    assert first.returncode == 0, first.output
    assert "asked s1" in first.output
    second = hd_env.hd("ask", "s2", "Q2", "--no-wait")
    assert second.returncode == 0, second.output
    assert "asked s2" in second.output
    for name in ("s1", "s2"):
        args = (hd_env.agent_dir(name) / "last-prompt-args").read_text(encoding="utf-8")
        assert args.strip() == ("--wait --until working --until blocked --timeout 5000")
    assert state(hd_env, "s1.ask-start").exists()
    no_state(hd_env, "s1.ask-end")
    assert state(hd_env, "s2.ask-start").exists()
    no_state(hd_env, "s2.ask-end")
    waited = hd_env.hd("wait", "s1", "s2")
    assert waited.returncode == 0, waited.output
    assert "=== s1 ===" in waited.output
    assert "=== s2 ===" in waited.output
    assert waited.output.count("STATUS: done") == 2
    assert "--- check:" not in waited.output
    sync = hd_env.hd("ask", "s2", "Q3", "--timeout", "12345")
    assert sync.returncode == 0, sync.output
    sync_args = (hd_env.agent_dir("s2") / "last-prompt-args").read_text(encoding="utf-8")
    assert sync_args.strip() == "--wait --timeout 12345"
    journal = hd_env.run_root / "journal.jsonl"
    assert len(journal.read_text(encoding="utf-8").splitlines()) == 3


def test_wait_batch_sigterm_cleans_up_wait_children(hd_env: HdEnv) -> None:
    """SIGTERM during ``hd wait`` terminates both wait children (batch wait)."""
    spawn(hd_env, "s1", "sidekick")
    spawn(hd_env, "s2", "sidekick")
    waiting_hook(hd_env)
    ask(hd_env, "s1", "Check 1.")
    ask(hd_env, "s2", "Check 2.")
    hd_env.hook(
        "on-wait",
        "import signal\n"
        "target = sys.argv[1]\n"
        "name = target.rsplit('-', 1)[0]\n"
        "fake = Path(os.environ['FAKE_DIR'])\n"
        "(fake / f'{name}.waiting').touch()\n"
        "def stop(signum, frame):\n"
        "    (fake / f'{name}.terminated').touch()\n"
        "    raise SystemExit(143)\n"
        "signal.signal(signal.SIGTERM, stop)\n"
        "deadline = time.monotonic() + 30\n"
        "while time.monotonic() < deadline:\n"
        "    if (fake / 'wait-release').exists():\n"
        "        break\n"
        "    time.sleep(0.02)\n",
    )
    process = hd_env.popen("wait", "s1", "s2", "--timeout", "60000")
    try:
        wait_for(hd_env.fake / "s1.waiting")
        wait_for(hd_env.fake / "s2.waiting")
        process.terminate()
        gone = hd_env.collected(process)
        assert gone.returncode == 143, gone.output
        wait_for(hd_env.fake / "s1.terminated")
        wait_for(hd_env.fake / "s2.terminated")
    finally:
        (hd_env.fake / "wait-release").touch()
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=30)


def test_ask_no_wait_startup_timeout_stays_failed_and_keeps_reservation(hd_env: HdEnv) -> None:
    spawn(hd_env, "w1")
    spawn(hd_env, "w2")
    hd_env.hook(
        "on-prompt",
        "sys.stderr.write('timeout waiting\\n')\nraise SystemExit(1)\n",
    )
    failed = hd_env.hd("ask", "w1", "Q1", "--no-wait")
    assert failed.returncode == 1
    assert "timeout waiting" in failed.output
    assert "STATUS: still_working" not in failed.output
    no_state(hd_env, "w1.ask-end")
    blocked = hd_env.hd("ask", "w2", "Q2", "--no-wait")
    assert blocked.returncode == 1
    assert "active ask" in blocked.output


def test_advisor_slot_never_uses_the_review_ledger(hd_env: HdEnv) -> None:
    configure_advisor(hd_env)
    review_done(hd_env)
    spawn(hd_env, "adv", "advisor")
    assert ask(hd_env, "adv", "Advice on the fork.").returncode == 0
    assert ask(hd_env, "adv", "Same advice again at HEAD.").returncode == 0
    assert not (hd_env.run_root / "reviews.jsonl").exists()
    assert not hd_env.has_state("adv.review-id")


def test_skeptic_slot_is_exempt_from_the_review_gate(hd_env: HdEnv) -> None:
    (hd_env.fake / "pi-models").write_text("prov m1\n", encoding="utf-8")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "review-a": {"role": "reviewer", "model": "prov/m1"},
                "skeptic": {"role": "reviewer", "model": "prov/m1"},
            },
        }
    )
    review_done(hd_env)
    spawn(hd_env, "rva", "review-a")
    spawn(hd_env, "sk", "skeptic")
    assert ask(hd_env, "rva", "Round 1 review.").returncode == 0
    assert ask(hd_env, "sk", "Skeptic review of HEAD.").returncode == 0
    assert ask(hd_env, "sk", "Skeptic review again at HEAD.").returncode == 0

    (hd_env.repo / "src" / "a.txt").write_text("base\nfix1\n", encoding="utf-8")
    commit(hd_env, "src/a.txt", message="fix1")
    assert ask(hd_env, "rva", "Round 2 re-review.").returncode == 0
    assert ask(hd_env, "sk", "Skeptic review of the new HEAD.").returncode == 0

    ledger = (hd_env.run_root / "reviews.jsonl").read_text(encoding="utf-8")
    records = [json.loads(line) for line in ledger.splitlines()]
    assert [record["name"] for record in records] == ["rva", "rva"]
    assert not hd_env.has_state("sk.review-id")


def test_ask_red_runs_the_custom_fast_command(hd_env: HdEnv) -> None:
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        'Path("src").mkdir(exist_ok=True)\n'
        'Path("tests").mkdir(exist_ok=True)\n'
        'Path("src/impl.txt").write_text("hello\\n", encoding="utf-8")\n'
        'Path("tests/fast.sh").write_text("grep -q hello src/impl.txt\\n", encoding="utf-8")\n'
        'Path("tests/check.sh").write_text("true\\n", encoding="utf-8")\n'
        "write_payload(target)\n"
        'turn(session, "STATUS: done")\n',
    )
    answered = ask(
        hd_env,
        "w1",
        "Do the work.\nCheck: `bash tests/check.sh`\nRed: `bash tests/fast.sh`",
    )
    assert re.search(r"--- red: Red `bash tests/fast\.sh` exit=[1-9]\d*", answered.output)
    assert "grep: src/impl.txt" in state(hd_env, "w1.red-out").read_text(encoding="utf-8")
    assert "Check passes with the implementation reverted" not in answered.output
    assert state(hd_env, "w1.red-cmd").read_text(encoding="utf-8").strip() == ("bash tests/fast.sh")
    red_exit = state(hd_env, "w1.red-exit").read_text(encoding="utf-8").strip()
    assert red_exit != "0" and red_exit.isdigit()


def test_ask_red_broken_custom_command_reports_error_before_revert(hd_env: HdEnv) -> None:
    spawn(hd_env, "w1")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        'Path("src").mkdir(exist_ok=True)\n'
        'Path("tests").mkdir(exist_ok=True)\n'
        'Path("src/impl.txt").write_text("hello\\n", encoding="utf-8")\n'
        'Path("tests/check.sh").write_text("true\\n", encoding="utf-8")\n'
        "write_payload(target)\n"
        'turn(session, "STATUS: done")\n',
    )
    answered = ask(
        hd_env,
        "w1",
        "Do the work.\nCheck: `bash tests/check.sh`\nRed: `bash tests/typo.sh`",
    )
    assert "--- red: error exit=1" in answered.output
    assert "failed on implemented tree" in answered.output
    no_state(hd_env, "w1.red-exit")


def test_ask_red_stub_is_rejected_by_worker_brief_validation(hd_env: HdEnv) -> None:
    spawn(hd_env, "w1")
    done_hook(hd_env)
    rejected = hd_env.hd("ask", "w1", VALID_BRIEF + "Red: `true`\n", "--no-wait")
    assert rejected.returncode == 1
    assert "Red must run a real verification command" in rejected.output
    assert hd_env.prompt_calls() == 0
    no_state(hd_env, "w1.ask-start")


def test_ask_claims_ignore_colon_after_a_location(hd_env: HdEnv) -> None:
    (hd_env.repo / "src" / "a.txt").write_text(
        "".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8"
    )
    spawn(hd_env, "s1", "scout")
    hd_env.hook(
        "on-prompt",
        "target, session, attempt = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "write_payload(\n"
        "    target,\n"
        "    '- `.github/risk-tiers.yml:1-20`: `just check`\\n'\n"
        "    '- `src/a.txt:5` — `l5`',\n"
        ")\n"
        'turn(session, "STATUS: done")\n',
    )
    answered = ask(hd_env, "s1", "Read the file.")
    assert "--- claims: 1 cited, 0 not found" in answered.output


def test_peek_falls_back_to_the_visible_screen(hd_env: HdEnv) -> None:
    spawn(hd_env, "w1")
    (hd_env.fake / "recent-read-fail").write_text("1\n", encoding="utf-8")
    (hd_env.fake / "visible-screen").write_text("LIVE\n", encoding="utf-8")
    peeked = hd_env.hd("peek", "w1")
    assert peeked.returncode == 0, peeked.output
    assert peeked.output == "LIVE\n"


def test_wait_any_returns_the_first_finish_and_lists_pending(hd_env: HdEnv) -> None:
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    waiting_hook(hd_env)
    assert "STATUS: still_working" in ask(hd_env, "s1", "Check 1.").output
    assert "STATUS: still_working" in ask(hd_env, "s2", "Check 2.").output
    ready = hd_env.fake / "s2-ready"
    hd_env.hook(
        "on-wait",
        "target = sys.argv[1]\n"
        f"ready = Path({str(ready)!r})\n"
        "if target.startswith('s2-'):\n"
        "    ready.write_text('1\\n', encoding='utf-8')\n"
        "    raise SystemExit(0)\n"
        "deadline = time.monotonic() + 10\n"
        "while time.monotonic() < deadline and not ready.exists():\n"
        "    time.sleep(0.01)\n"
        "raise SystemExit(1)\n",
    )
    waited = hd_env.hd("wait", "--any", "s1", "s2", "--timeout", "30000")
    assert waited.returncode == 0, waited.output
    assert "=== s2 ===" in waited.output
    assert "from s2-" in waited.output
    assert "=== s1 ===" not in waited.output
    assert "--- still_working: s1" in waited.output
    assert not hd_env.has_state("s1.ask-end")


def test_wait_any_all_timeouts_fall_back_to_the_batch_verdict(hd_env: HdEnv) -> None:
    spawn(hd_env, "s1", "scout")
    spawn(hd_env, "s2", "scout")
    waiting_hook(hd_env)
    assert "STATUS: still_working" in ask(hd_env, "s1", "Check 1.").output
    assert "STATUS: still_working" in ask(hd_env, "s2", "Check 2.").output
    hd_env.hook("on-wait", "raise SystemExit(1)\n")
    waited = hd_env.hd("wait", "--any", "s1", "s2", "--timeout", "5000")
    assert waited.returncode == 0, waited.output
    assert "=== s1 ===" in waited.output
    assert "=== s2 ===" in waited.output
    assert waited.output.count("STATUS: still_working") == 2
    assert "--- still_working:" not in waited.output
