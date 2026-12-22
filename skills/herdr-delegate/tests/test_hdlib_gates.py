from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import hdlib.ask as hd_ask
import hdlib.brief as brief
import hdlib.config as hd_config
import hdlib.env as hd_env
import hdlib.gates as gates
import hdlib.gitops as gitops
import hdlib.journal as journal
import hdlib.locks as locks
import hdlib.reply as reply
import hdlib.state as state
import hdlib.verify as verify
import pytest
from conftest import pid_alive
from hdlib.errors import HdError

VALID_BRIEF = """\
Goal: add two observable behaviors.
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


def git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-c", "user.name=test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def init_repo(path: Path) -> Path:
    repo = path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    return repo


def commit(repo: Path, message: str) -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)


def write_jsonl(path: Path, *records: object) -> str:
    text = "".join(json.dumps(record) + "\n" for record in records)
    path.write_text(text, encoding="utf-8")
    return text


def directory_with_agents(path: Path, name: str, role: str, cwd: Path, started: int = 100) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.role").write_text(f"{role}\n", encoding="utf-8")
    (path / f"{name}.cwd").write_text(f"{cwd}\n", encoding="utf-8")
    (path / f"{name}.ask-start").write_text(f"{started}\n", encoding="utf-8")
    return path


def test_reply_status_literals_and_substrings() -> None:
    assert reply.reply_done("STATUS: done")
    assert reply.reply_done("СТАТУС: готово")
    assert not reply.reply_done("STATUS: failed")
    assert reply.reply_needs_decision("STATUS: needs_decision")
    assert reply.reply_done("STATUS: partially done")
    assert reply.reply_done("STATUS: не готово")
    assert not reply.reply_done("no status here")
    assert reply.reply_done("whatever STATUS done")
    assert reply.reply_done("prefix СТАТУС готово")


def test_reply_uses_last_status_line_and_ignores_prose() -> None:
    text = "No findings.\nSTATUS: done\nSTATUS: needs_decision"
    assert not reply.reply_done(text)
    assert reply.reply_needs_decision(text)
    prose = "I cannot emit STATUS: done until you answer.\nSTATUS: needs_decision"
    assert not reply.reply_done(prose)
    assert reply.reply_needs_decision(prose)


def test_session_mark_read_two_line_and_legacy(tmp_path: Path) -> None:
    two = tmp_path / "two.mark"
    two.write_text("/sessions/s.jsonl\n12\n", encoding="utf-8")
    assert reply.session_mark_read(two) == ("/sessions/s.jsonl", 12)
    one = tmp_path / "one.mark"
    one.write_text("/sessions/s.jsonl 7\n", encoding="utf-8")
    assert reply.session_mark_read(one) == ("/sessions/s.jsonl", 7)
    assert reply.session_mark_read(tmp_path / "missing.mark") == ("", 0)
    broken = tmp_path / "broken.mark"
    broken.write_text("no offset\n", encoding="utf-8")
    assert reply.session_mark_read(broken) == ("no offset", 0)


def test_new_entries_accepts_two_line_and_legacy_marks(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"
    session.write_text("a\nb\nc\nd\n", encoding="utf-8")
    assert reply.new_entries(session, None) == ["a", "b", "c", "d"]
    assert reply.new_entries(session, (str(session), 2)) == ["c", "d"]
    assert reply.new_entries(session, ("/other/s.jsonl", 2)) == ["a", "b", "c", "d"]
    legacy = tmp_path / "w1.mark"
    legacy.write_text(f"{session} 3\n", encoding="utf-8")
    assert reply.new_entries(session, reply.session_mark_read(legacy)) == ["d"]
    with pytest.raises(HdError, match="no session file"):
        reply.new_entries(tmp_path / "absent.jsonl", None)


def test_pi_jsonl_preserves_unicode_separator_before_and_after_mark(tmp_path: Path) -> None:
    session = tmp_path / "s.jsonl"

    def record(text: str) -> str:
        return json.dumps(
            {
                "type": "message",
                "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
            },
            ensure_ascii=False,
        )

    first, current = record("Alpha\u2028Beta"), record("Current")
    session.write_text(first + "\n", encoding="utf-8")
    assert reply.reply_text(reply.new_entries(session, None)) == "Alpha\u2028Beta"
    mark = tmp_path / "w1.mark"
    mark.write_text(f"{session}\n1\n", encoding="utf-8")
    with session.open("a", encoding="utf-8") as handle:
        handle.write(current + "\n")
    entries = reply.new_entries(session, None)
    assert entries == [first, current]
    assert "\n".join(reply.reply_text([entry]) for entry in entries) == "Alpha\u2028Beta\nCurrent"
    assert reply.reply_text(reply.new_entries(session, reply.read_mark_file(mark))) == "Current"


def test_reply_text_pi(tmp_path: Path) -> None:
    pi = [
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "old"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "message",
                "message": {"role": "user", "content": [{"type": "text", "text": "q"}]},
            }
        ),
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "line1"},
                        {"type": "text", "text": "line2"},
                    ],
                },
            }
        ),
    ]
    assert reply.reply_text(pi) == "line1\nline2"


def test_provider_error_pi() -> None:
    pi = [
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "stopReason": "error",
                    "errorMessage": "boom",
                },
            }
        )
    ]
    assert reply.provider_error(pi) == "boom"
    without_message = [
        json.dumps({"type": "message", "message": {"role": "assistant", "stopReason": "error"}})
    ]
    assert reply.provider_error(without_message) == "unknown error"
    assert reply.provider_error([pi[0]].copy()) == "boom"


def test_provider_errors_collects_recoverable_errors_in_order() -> None:
    pi = [
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "overloaded",
            },
        },
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
            },
        },
    ]
    assert reply.provider_errors(pi) == ["overloaded"]
    assert reply.provider_error(pi) == ""
    without_message = [{"type": "message", "message": {"role": "assistant", "stopReason": "error"}}]
    assert reply.provider_errors(without_message) == ["unknown error"]
    assert reply.provider_errors([]) == []


def test_sanitize_provider_error_redacts_credentials() -> None:
    assert (
        reply.sanitize_provider_error("401: Invalid x-api-key: fake-review-key")
        == "401: Invalid x-api-key: [REDACTED]"
    )
    assert reply.sanitize_provider_error("Authorization: tok123") == "Authorization: [REDACTED]"
    assert reply.sanitize_provider_error("Bearer tok123") == "Bearer [REDACTED]"
    assert reply.sanitize_provider_error("password='hunter2'") == "password=[REDACTED]"
    assert reply.sanitize_provider_error("key sk-1234567890") == "key [REDACTED]"
    assert "secret-jwt" not in reply.sanitize_provider_error(
        "401: Authorization: Bearer secret-jwt"
    )
    assert (
        reply.sanitize_provider_error("https://user:pass@example.com")
        == "https://[REDACTED]@example.com"
    )
    quoted_and_url = reply.sanitize_provider_error(
        '401: {"x-api-key": "fake-review-key"}; connecting to https://fake-review-token@example.com'
    )
    assert "fake-review-key" not in quoted_and_url
    assert "fake-review-token" not in quoted_and_url
    assert "https://[REDACTED]@example.com" in quoted_and_url


def test_reply_ts_reads_session_completion_timestamps() -> None:
    pi = [
        {
            "type": "message",
            "timestamp": "2026-01-01T00:01:45Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "old"}]},
        },
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "new"}],
                "timestamp": "1970-01-01T00:01:46Z",
            },
        },
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "stopReason": "error",
                "errorMessage": "x",
                "timestamp": 999000,
            },
        },
    ]
    assert reply.reply_ts(pi) == 106
    numeric_ms = [
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "timestamp": 1700000005123,
            },
        }
    ]
    assert reply.reply_ts(numeric_ms) == 1700000005
    seconds = [
        {
            "type": "message",
            "timestamp": 105,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        }
    ]
    assert reply.reply_ts(seconds) == 105
    assert reply.reply_ts([{"type": "message", "message": {"role": "assistant"}}]) is None
    stale_progress = [
        {
            "type": "message",
            "timestamp": "1970-01-01T00:01:43Z",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "working"}]},
        },
        {
            "type": "message",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "STATUS: done"}]},
        },
    ]
    assert reply.reply_ts(stale_progress) is None
    assert reply.error_ts(pi) == 999000
    boolean = [
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "timestamp": True,
            },
        }
    ]
    assert reply.reply_ts(boolean) is None


def test_brief_validate_worker_acceptance_and_check() -> None:
    brief.validate_worker_brief(VALID_BRIEF, brief.extract_check(VALID_BRIEF))
    missing = VALID_BRIEF.replace("Traps:\n- none — fixture\n", "")
    with pytest.raises(HdError) as raised:
        brief.validate_worker_brief(missing, "true")
    message = str(raised.value)
    assert "Traps" in message
    assert "Check must run a real verification command (rejected stub: true)" in message
    assert "Fix the brief per the brief skill." in message
    assert "skills/brief/SKILL.md" not in message
    with pytest.raises(HdError, match="Check command cannot be empty"):
        brief.validate_worker_brief(VALID_BRIEF, "")


def test_brief_should_validate_worker_trigger() -> None:
    assert not brief.should_validate_worker_brief(
        "worker", "short inline", brief_from_file=False, already_validated=False
    )
    assert not brief.should_validate_worker_brief(
        "worker", "just a decision", brief_from_file=True, already_validated=True
    )
    assert brief.should_validate_worker_brief(
        "worker", "Goal: x\n", brief_from_file=False, already_validated=False
    )
    assert brief.should_validate_worker_brief(
        "worker", "Requirements:\n- R1: x", brief_from_file=False, already_validated=False
    )
    assert brief.should_validate_worker_brief(
        "worker", "anything", brief_from_file=True, already_validated=False
    )
    assert not brief.should_validate_worker_brief(
        "scout", "Goal: x\n", brief_from_file=True, already_validated=False
    )
    assert not brief.should_validate_worker_brief(
        "worker", "Goal: x\n", brief_from_file=True, already_validated=True
    )


def test_brief_extract_fields_and_readonly() -> None:
    assert brief.extract_check("Check: `just check`") == "just check"
    assert brief.extract_check("Check: `a && b` trailing") == "a && b"
    assert brief.extract_check("Check: true") == "true"
    assert brief.extract_check("Check:   ") == ""
    assert brief.extract_check("Context:\nCheck: nope") == "nope"
    assert brief.extract_red("Red: skip") == "skip"
    assert brief.extract_scope_paths("Scope: `./src/` `tests/a.txt`") == ["src/", "tests/a.txt"]
    assert brief.extract_scope_paths("Context: `x`") == []
    with pytest.raises(HdError, match="Check: is not allowed for read-only role scout"):
        brief.validate_readonly_brief("scout", "Check: `true`")
    with pytest.raises(HdError, match="read-only role reviewer"):
        brief.validate_readonly_brief("reviewer", "Check:")
    brief.validate_readonly_brief("researcher", "No check")
    brief.validate_readonly_brief("worker", "Check: `true`")


def test_brief_section_rules() -> None:
    shorthand = """\
Goal: x
Context: y
Decisions: z
Requirements:
- R1: a
- R2: b
- R3: c
Acceptance: tests for R1-R3
Scope: `src/a.txt`
Check: `true`
"""
    with pytest.raises(HdError) as raised:
        brief.validate_worker_brief(shorthand, "true")
    message = str(raised.value)
    assert 'Acceptance needs at least 3 "input → expected" case line(s) (one per line), found 0'
    assert 'Acceptance needs a non-empty "Seam:" line' in message
    empty = VALID_BRIEF.replace("Removes: nothing\n", "Removes:\n").replace(
        "Traps:\n- none — fixture\n", "Traps:\n   \n"
    )
    with pytest.raises(HdError, match="empty section\\(s\\): Removes, Traps"):
        brief.validate_worker_brief(empty, "test -f x")
    no_scope = VALID_BRIEF.replace("Scope: `src/a.txt` `src/b.txt`", "Scope: src/")
    with pytest.raises(HdError, match="Scope needs at least one backticked path"):
        brief.validate_worker_brief(no_scope, "test -f x")
    empty_scope = VALID_BRIEF.replace("Scope: `src/a.txt` `src/b.txt`", "Scope: ``")
    with pytest.raises(HdError, match="Scope needs at least one backticked path"):
        brief.validate_worker_brief(empty_scope, "test -f x")
    no_seam = VALID_BRIEF.replace("- Seam: the command under test.\n", "")
    with pytest.raises(HdError, match='Acceptance needs a non-empty "Seam:" line'):
        brief.validate_worker_brief(no_seam, "test -f x")


def test_brief_acceptance_cases_and_coverage() -> None:
    crammed = VALID_BRIEF.replace(
        "- R1: input-a → expected-a\n- R2: input-b → expected-b",
        "Acceptance: a -> b; c -> d",
    )
    with pytest.raises(HdError, match="found 1"):
        brief.validate_worker_brief(crammed, "test -f x")
    red_green = VALID_BRIEF.replace(
        "- R1: input-a → expected-a\n- R2: input-b → expected-b",
        "- Run TDD red → green\n- Run TDD red -> green",
    )
    with pytest.raises(HdError, match="found 0"):
        brief.validate_worker_brief(red_green, "test -f x")
    collision = VALID_BRIEF.replace(
        "- R1: the first behavior is observable.\n- R2: the second behavior is observable.",
        "- R1: the first behavior is observable.\n- R10: the tenth behavior is observable.",
    ).replace(
        "- R1: input-a → expected-a\n- R2: input-b → expected-b",
        "- R10: input-a → expected-a",
    )
    with pytest.raises(HdError, match='missing "input → expected" case line\\(s\\) for: R1'):
        brief.validate_worker_brief(collision, "test -f x")
    seam_outside = VALID_BRIEF.replace("- Seam: the command under test.\n", "").replace(
        "Context:\n", "Context:\n- Seam: not inside acceptance\n"
    )
    with pytest.raises(HdError, match='Acceptance needs a non-empty "Seam:" line'):
        brief.validate_worker_brief(seam_outside, "test -f x")


def test_brief_rejects_stub_checks() -> None:
    for stub in ("true", ":", "git diff --check", "npx jest --listTests"):
        content = VALID_BRIEF.replace("Check: `test -f src/a.txt`", f"Check: {stub}")
        with pytest.raises(HdError, match=f"rejected stub: {stub}"):
            brief.validate_worker_brief(content, stub)
    chained = VALID_BRIEF.replace(
        "Check: `test -f src/a.txt`", "Check: `git diff --check && test -f src/a.txt`"
    )
    brief.validate_worker_brief(chained, "git diff --check && test -f src/a.txt")


def test_run_check_timeout_kills_grandchild(tmp_path: Path) -> None:
    marker = tmp_path / "marker.txt"
    command = f"( sleep 0.5 && printf x > {shlex.quote(str(marker))} ) & sleep 10"
    started = time.monotonic()
    rc, _ = verify.run_check(command, cwd=tmp_path, timeout_s=0.2)
    assert rc == 124
    assert time.monotonic() - started < 5.0
    time.sleep(0.8)
    assert not marker.exists()


def test_run_check_records_exit_and_output(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rc, output = verify.run_check(
        "printf 'hello\\n' && exit 3", cwd=tmp_path, run_dir=run_dir, name="w1"
    )
    assert rc == 3
    assert output == "hello\n"
    assert (run_dir / "w1.check-exit").read_text() == "3\n"
    assert (run_dir / "w1.check-out").read_text() == "hello\n"
    assert verify.run_check("", cwd=tmp_path, run_dir=run_dir, name="w1") == (0, "")
    assert not (run_dir / "w1.check-exit").exists()


def test_run_check_records_shell_status_for_signaled_bash(tmp_path: Path) -> None:
    assert verify.run_check("kill -TERM $$", cwd=tmp_path, run_dir=tmp_path, name="w1") == (
        143,
        "",
    )
    assert (tmp_path / "w1.check-exit").read_bytes() == b"143\n"


def test_run_check_ignores_eperm_only_after_reaping_group_leader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    killpg = os.killpg
    delivered: list[int] = []
    denied: list[tuple[int, int]] = []

    def deny_after_reap(pgid: int, signum: int) -> None:
        if signum in (0, signal.SIGKILL):
            try:
                os.kill(pgid, 0)
            except ProcessLookupError:
                denied.append((pgid, signum))
                raise PermissionError(errno.EPERM, os.strerror(errno.EPERM)) from None
        killpg(pgid, signum)
        delivered.append(signum)

    monkeypatch.setattr(os, "killpg", deny_after_reap)
    result, _ = verify.run_check(
        "exec sleep 10", cwd=tmp_path, timeout_s=0.2, run_dir=tmp_path, name="w1"
    )
    assert result == 124
    assert (tmp_path / "w1.check-exit").read_bytes() == b"124\n"
    assert delivered == [signal.SIGTERM]
    assert len(denied) == 1
    pgid, signum = denied[0]
    assert signum == signal.SIGKILL
    assert not pid_alive(pgid)


def test_run_check_records_exit_and_replaces_invalid_utf8(tmp_path: Path) -> None:
    assert verify.run_check(
        r"printf 'a\377z\n'; exit 7", cwd=tmp_path, run_dir=tmp_path, name="w1"
    ) == (7, "a�z\n")
    assert (tmp_path / "w1.check-exit").read_text(encoding="utf-8") == "7\n"
    assert (tmp_path / "w1.check-out").read_text(encoding="utf-8") == "a�z\n"


def test_run_red_timeout_kills_grandchild_and_restores(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "impl.txt").write_text("base\n", encoding="utf-8")
    (repo / "tests" / "check.sh").write_text("true\n", encoding="utf-8")
    commit(repo, "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "impl.txt").write_text("worker\n", encoding="utf-8")
    (repo / "tests" / "check.sh").write_text("worker check\n", encoding="utf-8")
    new = repo / "src" / "new.sh"
    new.write_text("#!/bin/sh\n", encoding="utf-8")
    new.chmod(0o755)
    marker = tmp_path / "marker.txt"
    command = f"( sleep 0.5 && printf x > {shlex.quote(str(marker))} ) & sleep 10"
    red = tmp_path / "state" / "w1.red"
    red.parent.mkdir()
    rc = verify.run_red(
        command,
        cwd=repo,
        red=red,
        base=base,
        changed=["tests/check.sh", "src/impl.txt", "src/new.sh"],
        check_exit="0",
        done=True,
        timeout_s=0.2,
        exit_path=tmp_path / "state" / "w1.red-exit",
    )
    assert rc == 124
    time.sleep(0.8)
    assert not marker.exists()
    assert (tmp_path / "state" / "w1.red-exit").read_text() == "124\n"
    assert (repo / "src" / "impl.txt").read_text() == "worker\n"
    assert (repo / "src" / "new.sh").stat().st_mode & stat.S_IXUSR
    assert not red.exists()


def test_run_scope_bash_glob_semantics() -> None:
    scope = ["src/", "tests/*.txt", "neg/[^x].txt"]
    changed = ["src/a/b.py", "tests/t.txt", "neg/y.txt", "neg/x.txt", "other/x.py"]
    assert verify.run_scope(scope=scope, changed=changed) == ["neg/x.txt", "other/x.py"]
    assert verify.scope_matches(changed, scope) == ["neg/x.txt", "other/x.py"]
    assert verify.scope_pattern_matches("neg/y.txt", "neg/[!x].txt")
    assert not verify.scope_pattern_matches("neg/x.txt", "neg/[!x].txt")
    assert verify.scope_pattern_matches("a/b", "a/?")
    assert not verify.scope_pattern_matches("a/bb", "a/?")
    assert verify.scope_pattern_matches("src/a/b.py", "src/")
    assert not verify.scope_pattern_matches("src2/a.py", "src/")


def test_run_scope_matches_posix_class_and_escaped_brackets() -> None:
    changed = ["tests/test_1.py", "tests/test_a.py", "docs/[draft].md", "docs/draft.md"]
    scope = [r"tests/test_[[:digit:]].py", r"docs/\[draft\].md"]
    assert verify.run_scope(changed=changed, scope=scope) == ["tests/test_a.py", "docs/draft.md"]


def test_run_scope_matches_literal_bracketed_route_paths() -> None:
    route = "web/src/app/(cabinet)/app/accounts/[accountId]/billing/page.tsx"
    catchall = "web/src/app/docs/[...slug]/page.tsx"
    other = "web/src/app/(cabinet)/app/accounts/[accountId]/team/page.tsx"
    assert verify.run_scope(changed=[route, catchall, other], scope=[route, catchall]) == [other]
    assert verify.scope_pattern_matches(route, route)
    assert verify.scope_pattern_matches(route, "web/src/app/(cabinet)/app/accounts/[accountId]/")


def test_run_scope_treats_inputs_as_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    startup = tmp_path / "startup.bash"
    startup.write_text("exit 99\n", encoding="utf-8")
    monkeypatch.setenv("BASH_ENV", str(startup))
    marker = tmp_path / "marker"
    substitution = f"$(touch {shlex.quote(str(marker))})"
    odd_path = os.fsdecode(b"  odd\r\n\\\xff")
    assert verify.run_scope(
        changed=["src*/nested/file", "src-real/file", substitution, odd_path],
        scope=["src*/", f"pattern/{substitution}"],
    ) == ["src-real/file", substitution, odd_path]
    assert not marker.exists()


def test_run_scope_stateful_uses_scope_file_and_role_policy(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "w1.scope").write_text("src/\n", encoding="utf-8")
    assert verify.run_scope(
        changed=["src/a.py", "other/x.py"], run_dir=run_dir, name="w1", role="worker"
    ) == ["other/x.py"]
    (run_dir / "w2.scope").write_text("", encoding="utf-8")
    assert verify.run_scope(changed=["other/x.py"], run_dir=run_dir, name="w2", role="worker") == []
    assert verify.run_scope(
        changed=["other/x.py"], run_dir=run_dir, name="w2", role="reviewer"
    ) == ["other/x.py"]


@pytest.mark.parametrize("raw_deletion", [False, True], ids=["unicode", "unicode-and-raw"])
def test_run_scope_round_trips_git_paths_in_state_and_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, raw_deletion: bool
) -> None:
    repo = init_repo(tmp_path)
    unicode_path = "released\u2028notes.md"
    raw_path = b"caf\xe9.md"
    (repo / unicode_path).write_text("worker\n", encoding="utf-8")
    blob = git(repo, "hash-object", "-w", "--", unicode_path).strip().encode("ascii")
    tree = (
        subprocess.run(
            ["git", "mktree", "-z"],
            cwd=repo,
            input=b"100644 blob " + blob + b"\t" + raw_path + b"\0" if raw_deletion else b"",
            capture_output=True,
            check=True,
        )
        .stdout.decode("ascii")
        .strip()
    )
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("HERDR_PANE_ID", "test:p0")
    directory = hd_env.run_dir()
    state.write_cwd("w1", str(repo))
    state.write_base("w1", tree)
    state.write_scope("w1", ["*.md"])
    expected_paths = [os.fsdecode(raw_path), unicode_path] if raw_deletion else [unicode_path]
    displayed_paths = ["caf�.md", unicode_path] if raw_deletion else [unicode_path]

    assert verify.run_scope(run_dir=directory, name="w1") == []
    assert state.read_lines("w1", "changed") == expected_paths
    assert state.read_lines("w1", "outside") == []

    exact_scope = [unicode_path] if raw_deletion else [unicode_path, "must-not-match"]
    state.write_scope("w1", exact_scope)
    outside = expected_paths[:-1]
    assert verify.run_scope(run_dir=directory, name="w1") == outside
    assert state.read_scope("w1") == exact_scope
    assert state.read_lines("w1", "outside") == outside
    assert state.read("w1", "outside") == "\n".join(outside)
    journal.journal_ask("w1", None, run_dir=directory, run_root=tmp_path)
    event = json.loads((tmp_path / "journal.jsonl").read_bytes())
    assert event["changed"] == displayed_paths
    assert event["outside_scope"] == displayed_paths[:-1]
    assert event["scope"] == exact_scope


def test_restore_red_restores_added_modified_and_keeps_deleted_absent(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    red = tmp_path / "w1.red"
    files = red / "files"
    files.mkdir(parents=True)
    (files / "added.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    (files / "added.sh").chmod(0o755)
    (files / "modified.txt").write_text("worker\n", encoding="utf-8")
    os.symlink("new-target", files / "link")
    (root / "modified.txt").write_text("base\n", encoding="utf-8")
    os.symlink("old-target", root / "link")
    (root / "deleted.txt").write_text("base\n", encoding="utf-8")
    (red / "list").write_text(
        "added\tadded.sh\nmodified\tmodified.txt\nmodified\tlink\ndeleted\tdeleted.txt\n",
        encoding="utf-8",
    )
    assert verify.restore_red(root, red) == 4
    assert (root / "added.sh").read_text() == "#!/bin/sh\n"
    assert stat.S_IMODE((root / "added.sh").stat().st_mode) == 0o755
    assert (root / "modified.txt").read_text() == "worker\n"
    assert (root / "link").is_symlink()
    assert os.readlink(root / "link") == "new-target"
    assert not (root / "deleted.txt").exists()
    assert not red.exists()


def test_restore_red_keeps_backup_when_restore_fails(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "modified.txt").write_text("worker\n", encoding="utf-8")
    red = tmp_path / "w1.red"
    (red / "files").mkdir(parents=True)
    (red / "list").write_text("modified\tmissing-backup.txt\n", encoding="utf-8")
    with pytest.raises(HdError, match="red restore failed"):
        verify.restore_red(root, red)
    assert red.is_dir()
    assert (red / "list").is_file()
    assert (root / "modified.txt").read_text() == "worker\n"


def _red_fixture(tmp_path: Path) -> tuple[Path, str, Path]:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src" / "impl.txt").write_text("base\n", encoding="utf-8")
    (repo / "src" / "gone.txt").write_text("gone base\n", encoding="utf-8")
    (repo / "tests" / "check.sh").write_text("true\n", encoding="utf-8")
    commit(repo, "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "impl.txt").write_text("worker\n", encoding="utf-8")
    (repo / "src" / "gone.txt").unlink()
    new = repo / "src" / "new.sh"
    new.write_text("#!/bin/sh\n", encoding="utf-8")
    new.chmod(0o755)
    (repo / "tests" / "check.sh").write_text("worker check\n", encoding="utf-8")
    red = tmp_path / "state" / "w1.red"
    red.parent.mkdir()
    return repo, base, red


def test_run_red_backs_up_and_restores_worker_tree(tmp_path: Path) -> None:
    repo, base, red = _red_fixture(tmp_path)
    out_path = tmp_path / "state" / "w1.red-out"
    exit_path = tmp_path / "state" / "w1.red-exit"
    rc = verify.run_red(
        'test "$(cat src/impl.txt)" = base && test -f src/gone.txt && test ! -e src/new.sh',
        cwd=repo,
        red=red,
        base=base,
        changed=["tests/check.sh", "src/impl.txt", "src/gone.txt", "src/new.sh"],
        check_exit=0,
        done=True,
        out_path=out_path,
        exit_path=exit_path,
    )
    assert rc == 0
    assert exit_path.read_text() == "0\n"
    assert out_path.read_text() == "\n"
    assert (repo / "src" / "impl.txt").read_text() == "worker\n"
    assert not (repo / "src" / "gone.txt").exists()
    assert stat.S_IMODE((repo / "src" / "new.sh").stat().st_mode) == 0o755
    assert not red.exists()


@pytest.mark.parametrize(
    "filename", ["released\u2028notes.py", os.fsdecode(b"caf\xe9.py")], ids=["unicode", "raw"]
)
def test_run_red_restores_git_path_without_splitting(tmp_path: Path, filename: str) -> None:
    repo = init_repo(tmp_path)
    git(repo, "config", "core.quotePath", "false")
    path = repo / filename
    try:
        path.write_text("base\n", encoding="utf-8")
    except OSError as error:
        if filename == os.fsdecode(b"caf\xe9.py") and error.errno in (errno.EILSEQ, errno.EINVAL):
            pytest.skip(
                "filesystem does not accept a non-UTF-8 filename; Scope covers it via Git mktree"
            )
        raise
    commit(repo, "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    path.write_text("worker\n", encoding="utf-8")
    (repo / "test_notes.py").touch()
    red = tmp_path / "w1.red"
    assert (
        verify.run_red(
            f'test "$(cat {shlex.quote(path.name)})" = base',
            cwd=repo,
            red=red,
            base=base,
            changed=[path.name, "test_notes.py"],
            check_exit=0,
            done=True,
        )
        == 0
    )
    assert path.read_text(encoding="utf-8") == "worker\n"
    assert not red.exists()


def test_run_red_restores_modified_symlink(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    os.symlink("old-target", repo / "src" / "link")
    (repo / "tests" / "check.sh").write_text("true\n", encoding="utf-8")
    commit(repo, "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    (repo / "src" / "link").unlink()
    os.symlink("worker-target", repo / "src" / "link")
    (repo / "tests" / "check.sh").write_text("worker check\n", encoding="utf-8")
    red = tmp_path / "state" / "w1.red"
    red.parent.mkdir()
    rc = verify.run_red(
        'test "$(readlink src/link)" = old-target',
        cwd=repo,
        red=red,
        base=base,
        changed=["tests/check.sh", "src/link"],
        check_exit="0",
        done=True,
    )
    assert rc == 0
    assert os.readlink(repo / "src" / "link") == "worker-target"
    assert not red.exists()


def test_run_red_refuses_symlink_ancestor(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "real").mkdir()
    (repo / "real" / "impl.txt").write_text("base\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "check.sh").write_text("true\n", encoding="utf-8")
    commit(repo, "base")
    base = git(repo, "rev-parse", "HEAD").strip()
    os.symlink("real", repo / "link")
    red = tmp_path / "state" / "w1.red"
    red.parent.mkdir()
    with pytest.raises(HdError, match="through symlink link"):
        verify.run_red(
            "true",
            cwd=repo,
            red=red,
            base=base,
            changed=["tests/check.sh", "link/impl.txt"],
            check_exit="0",
            done=True,
        )
    assert (repo / "link").is_symlink()
    assert not red.exists()


def test_run_red_skip_conditions(tmp_path: Path) -> None:
    repo, base, red = _red_fixture(tmp_path)
    changed = ["tests/check.sh", "src/impl.txt"]
    common: dict[str, object] = {
        "cwd": repo,
        "red": red,
        "base": base,
        "changed": changed,
        "check_exit": "0",
        "done": True,
    }

    def skipped(**overrides: object) -> int | None:
        return verify.run_red("true", **{**common, **overrides})  # type: ignore[arg-type]

    assert skipped(done=False) is None
    assert skipped(red_skip=True) is None
    assert skipped(concurrent=True) is None
    assert skipped(check_exit=1) is None
    assert skipped(role="scout") is None
    assert skipped(changed=["tests/check.sh", "docs/notes.md"]) is None
    assert skipped(changed=[]) is None
    assert not red.exists()
    assert (repo / "src" / "impl.txt").read_text() == "worker\n"


def test_run_red_refuses_interrupted_backup(tmp_path: Path) -> None:
    repo, base, red = _red_fixture(tmp_path)
    red.mkdir(parents=True)
    (red / "list").write_text("added\tsrc/x\n", encoding="utf-8")
    with pytest.raises(HdError, match="interrupted red run"):
        verify.run_red(
            "true",
            cwd=repo,
            red=red,
            base=base,
            changed=["tests/check.sh", "src/impl.txt"],
            check_exit="0",
            done=True,
        )


def test_run_claims_counts_and_exact_details(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "a.txt").write_text(
        "".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8"
    )
    (repo / "src" / "strings.txt").write_text("needle\n", encoding="utf-8")
    commit(repo, "files")
    out = "\n".join(
        [
            "- `src/a.txt:5` — `l5`",
            "- `src/a.txt:2` — `l9`",
            "- `src/missing.txt:1` — `x`",
            "ABSENT: `needle`",
        ]
    )
    claims_path = tmp_path / "w1.claims"
    claims = verify.run_claims(out, cwd=repo, claims_path=claims_path)
    assert (claims.cited, claims.bad, claims.absent, claims.found) == (3, 2, 1, 1)
    assert claims.as_dict() == {"cited": 3, "bad": 2, "absent": 1, "found": 1}
    assert claims_path.read_text(encoding="utf-8") == (
        "3 2 1 1\n"
        "  src/a.txt:2 `l9`: not within 3 lines\n"
        "  src/missing.txt:1 `x`: no such file\n"
        "  ABSENT `needle`: src/strings.txt:1\n"
    )


def test_run_claims_refs_normalization_and_absents(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "old.txt").write_text("old1\nold2\nold3\n", encoding="utf-8")
    (repo / "src" / "multi.txt").write_text('foo(\n  "bar")\n', encoding="utf-8")
    (repo / "src" / "a.txt").write_text(
        "".join(f"l{index}\n" for index in range(1, 11)), encoding="utf-8"
    )
    commit(repo, "old")
    git(repo, "tag", "old-tag")
    git(repo, "commit", "-q", "--allow-empty", "-m", "after")
    (repo / "src" / "old.txt").unlink()
    out = "\n".join(
        [
            "- `HEAD~1:src/old.txt:2` — `old2`",
            "- `old-tag:./src/old.txt:3` — `  old3  `",
            "- `nosuchref:src/old.txt:1` — `old1`",
            '- `src/multi.txt:1-2` — `foo("bar")`',
            "- `src/a.txt:5` — `l5 ...`",
            "- `src/a.txt:5` — `:6`",
        ]
    )
    claims = verify.run_claims(out, cwd=repo)
    assert (claims.cited, claims.bad, claims.absent, claims.found) == (5, 1, 0, 0)
    assert claims.details == ("  nosuchref:src/old.txt:1 `old1`: no such file",)


def test_run_claims_trailing_punctuation_matches_local_and_git_ref(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "old.py").write_text("def old():\n    return old_value\n", encoding="utf-8")
    commit(repo, "old")
    (repo / "src" / "old.py").write_text("def old():\n    return changed\n", encoding="utf-8")
    (repo / "src" / "code.py").write_text("def value():\n    return value\n", encoding="utf-8")
    commit(repo, "new")
    out = "- `src/code.py:2` — `return value.`\n- `HEAD~1:src/old.py:2` — `return old_value;`"
    claims = verify.run_claims(out, cwd=repo)
    assert (claims.cited, claims.bad) == (2, 0)


def test_run_claims_trailing_punctuation_short_and_outside_window_rejected(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "code.py").write_text(
        "def foo():\n    return foo\n\n\n    return within_three\n    return outside_window\n",
        encoding="utf-8",
    )
    within = verify.run_claims("- `src/code.py:2` — `within_three.`", cwd=repo)
    assert (within.cited, within.bad) == (1, 0)
    foo = verify.run_claims("- `src/code.py:2` — `foo.`", cwd=repo)
    assert (foo.cited, foo.bad) == (1, 1)
    assert foo.details == ("  src/code.py:2 `foo.`: not within 3 lines",)
    outside = verify.run_claims("- `src/code.py:2` — `outside_window.`", cwd=repo)
    assert (outside.cited, outside.bad) == (1, 1)
    assert outside.details == ("  src/code.py:2 `outside_window.`: not within 3 lines",)
    out = (
        "- `src/code.py:2` — `foo.`\n"
        "- `src/code.py:2` — `within_three.`\n"
        "- `src/code.py:2` — `outside_window.`"
    )
    claims = verify.run_claims(out, cwd=repo)
    assert (claims.cited, claims.bad) == (3, 2)
    assert claims.details == (
        "  src/code.py:2 `foo.`: not within 3 lines",
        "  src/code.py:2 `outside_window.`: not within 3 lines",
    )


def test_run_claims_trailing_punctuation_only_quote_rejected(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "code.py").write_text("def value():\n    return value\n", encoding="utf-8")
    claims = verify.run_claims("- `src/code.py:2` — `...`", cwd=repo)
    assert (claims.cited, claims.bad) == (1, 1)
    assert claims.details[0].endswith(": not within 3 lines")


def test_claim_absent_matches_cap_at_ten(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "src").mkdir()
    (repo / "src" / "needles.txt").write_text(
        "".join(f"needle{index}\n" for index in range(1, 13)), encoding="utf-8"
    )
    commit(repo, "needles")
    matches = verify.claim_matches("needle", cwd=repo)
    assert len(matches) == 10
    assert matches[0] == "src/needles.txt:1"
    assert matches[-1] == "src/needles.txt:10"
    claims = verify.run_claims("ABSENT: `needle`", cwd=repo)
    assert (claims.absent, claims.found) == (1, 1)
    detail = claims.details[0]
    assert detail.count(", ") == 9
    assert "src/needles.txt:10" in detail
    assert "src/needles.txt:11" not in detail


def test_run_claims_tilde_path(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    (home / "note.txt").write_text("base\ntarget line\n", encoding="utf-8")
    claims = verify.run_claims("`~/note.txt:2` — `target line`", cwd=repo, home=home)
    assert (claims.cited, claims.bad) == (1, 0)


def test_run_claims_without_git_uses_grep(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
    claims = verify.run_claims("ABSENT: `two`", cwd=plain)
    assert (claims.absent, claims.found) == (1, 1)
    assert "./a.txt:2" in claims.details[0]


def test_tree_exclusivity_is_run_local(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    first = tmp_path / "run-first"
    second = tmp_path / "run-second"
    second.mkdir()
    directory_with_agents(first, "scout", "scout", repo)
    alive = lambda name: name == "scout"  # noqa: E731
    error = gates.check_tree_exclusivity("w1", "worker", run_dir=first, cwd=repo, alive=alive)
    assert error is not None
    assert "active ask" in error
    assert "scout (scout)" in error
    assert (
        gates.check_tree_exclusivity("w1", "worker", run_dir=second, cwd=repo, alive=alive) is None
    )
    assert (
        gates.check_tree_exclusivity(
            "w1", "worker", run_dir=tmp_path / "empty-run", cwd=repo, alive=alive
        )
        is None
    )
    (first / "scout.ask-end").write_text("101\n", encoding="utf-8")
    assert (
        gates.check_tree_exclusivity("w1", "worker", run_dir=first, cwd=repo, alive=alive) is None
    )


def test_tree_exclusivity_ignores_dead_and_non_worker_peers(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    run_dir = tmp_path / "run"
    directory_with_agents(run_dir, "scout", "scout", repo)
    dead = lambda name: False  # noqa: E731
    assert (
        gates.check_tree_exclusivity("w1", "worker", run_dir=run_dir, cwd=repo, alive=dead) is None
    )
    assert (
        gates.check_tree_exclusivity(
            "w9", "scout", run_dir=run_dir, cwd=repo, alive=lambda name: name == "scout"
        )
        is None
    )
    directory_with_agents(run_dir, "w1", "worker", repo)
    error = gates.check_tree_exclusivity(
        "w1", "worker", run_dir=run_dir, cwd=repo, alive=lambda name: name == "w1"
    )
    assert error is not None and "active ask" in error
    directory_with_agents(run_dir, "other", "worker", repo)
    error = gates.check_tree_exclusivity(
        "w9", "reviewer", run_dir=run_dir, cwd=repo, alive=lambda name: name == "other"
    )
    assert error is not None and "active worker" in error


def test_tree_exclusivity_idle_but_unsettled(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    run_dir = tmp_path / "run"
    directory_with_agents(run_dir, "sk", "sidekick", repo)
    alive = lambda name: name == "sk"  # noqa: E731
    error = gates.check_tree_exclusivity(
        "sk", "sidekick", run_dir=run_dir, cwd=repo, alive=alive, status=lambda _: "idle"
    )
    assert error is not None
    assert "previous ask is idle but unsettled" in error
    assert "hd wait sk" in error
    active = gates.check_tree_exclusivity(
        "sk", "sidekick", run_dir=run_dir, cwd=repo, alive=alive, status=lambda _: "working"
    )
    assert active is not None and "active ask" in active
    default = gates.check_tree_exclusivity("sk", "sidekick", run_dir=run_dir, cwd=repo, alive=alive)
    assert default is not None and "active ask" in default


def test_is_red_skip_with_reason() -> None:
    assert brief.is_red_skip("skip (docs only)")
    assert brief.is_red_skip("skip — refactor")
    assert brief.is_red_skip("skip: no behavior change")
    assert brief.is_red_skip("skip reason")
    assert brief.is_red_skip("skip")
    assert not brief.is_red_skip("skip-check.sh")
    assert not brief.is_red_skip("skip_test")
    assert not brief.is_red_skip("skip-check")
    brief.validate_worker_brief(VALID_BRIEF + "Red: skip (docs only)\n", "test -f src/a.txt")


def test_run_claims_multi_backtick_and_internal_ellipsis(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "doc.md").write_text("first\n- Base branch: `dev`\n", encoding="utf-8")
    (repo / "code.py").write_text(
        "import os\ndef handle_request(req: Request, ctx: Context) -> Response:\n",
        encoding="utf-8",
    )
    multi = verify.run_claims("- `doc.md:2` — ``- Base branch: `dev` ``", cwd=repo)
    assert (multi.cited, multi.bad) == (1, 0)
    elided = verify.run_claims("- `code.py:2` — `def handle_request(...) -> Response:`", cwd=repo)
    assert (elided.cited, elided.bad) == (1, 0)
    short = verify.run_claims("- `code.py:2` — `a ... b`", cwd=repo)
    assert (short.cited, short.bad) == (1, 1)
    out_of_order = verify.run_claims("- `code.py:2` — `Response ... def handle_request`", cwd=repo)
    assert (out_of_order.cited, out_of_order.bad) == (1, 1)


def test_run_claims_accepts_literal_ellipsis_in_code(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "code.py").write_text("def f() -> tuple[str, ...]:\n", encoding="utf-8")
    claims = verify.run_claims("- `code.py:1` — `tuple[str, ...]`", cwd=repo)
    assert (claims.cited, claims.bad) == (1, 0)


def test_run_claims_elided_quote_does_not_count_discarded_punctuation(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "code.py").write_text(
        "def _quote_matches_window(window: str):\n    return value\n", encoding="utf-8"
    )
    claims = verify.run_claims("- `code.py:1` — `def ... window.`", cwd=repo)
    assert (claims.cited, claims.bad) == (1, 1)
    elided_semi = verify.run_claims("- `code.py:2` — `return ...;`", cwd=repo)
    assert (elided_semi.cited, elided_semi.bad) == (1, 1)


def test_run_claims_backtick_stripped_match(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "doc.md").write_text(
        "(`hd` matches it literally against `start-end \u00b1 3`)\n`a` `b`\n",
        encoding="utf-8",
    )
    commit(repo, "doc")
    local = verify.run_claims("- `doc.md:1` \u2014 `hd matches it literally against`", cwd=repo)
    assert (local.cited, local.bad) == (1, 0)
    ref = verify.run_claims("- `HEAD:doc.md:1` \u2014 `hd matches it literally against`", cwd=repo)
    assert (ref.cited, ref.bad) == (1, 0)
    elided = verify.run_claims("- `doc.md:1` \u2014 `hd matches ... start-end \u00b1 3`", cwd=repo)
    assert (elided.cited, elided.bad) == (1, 0)
    short = verify.run_claims("- `doc.md:2` \u2014 `ab`", cwd=repo)
    assert (short.cited, short.bad) == (1, 1)
    fabricated = verify.run_claims("- `doc.md:1` \u2014 `hd matches something else`", cwd=repo)
    assert (fabricated.cited, fabricated.bad) == (1, 1)


def test_run_claims_leading_ellipsis(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "code.py").write_text(
        "DEFAULT_TIMEOUT_MS = 540000\n"
        "def handle_request(req: Request, ctx: Context) -> Response:\n",
        encoding="utf-8",
    )
    plain = verify.run_claims("- `code.py:1` \u2014 `...DEFAULT_TIMEOUT_MS = 540000`", cwd=repo)
    assert (plain.cited, plain.bad) == (1, 0)
    punct = verify.run_claims("- `code.py:1` \u2014 `\u2026DEFAULT_TIMEOUT_MS = 540000;`", cwd=repo)
    assert (punct.cited, punct.bad) == (1, 0)
    internal = verify.run_claims(
        "- `code.py:2` \u2014 `...handle_request(...) -> Response:`", cwd=repo
    )
    assert (internal.cited, internal.bad) == (1, 0)
    short = verify.run_claims("- `code.py:1` \u2014 `...540`", cwd=repo)
    assert (short.cited, short.bad) == (1, 1)
    only = verify.run_claims("- `code.py:1` \u2014 `......`", cwd=repo)
    assert (only.cited, only.bad) == (1, 1)
    (repo / "spread.ts").write_text("const out = { ...id };\n", encoding="utf-8")
    spread = verify.run_claims("- `spread.ts:1` \u2014 `...id`", cwd=repo)
    assert (spread.cited, spread.bad) == (1, 0)


def test_run_claims_unterminated_quote_counts_and_resumes_scanning(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    (repo / "x").write_text("first\n", encoding="utf-8")
    claims = verify.run_claims("`x:1` — ```oops; `missing:1` — `bogus`", cwd=repo)
    assert (claims.cited, claims.bad) == (2, 2)
    assert any("unterminated quote" in detail for detail in claims.details)
    second = verify.run_claims("`missing:1` — ``", cwd=repo)
    assert (second.cited, second.bad) == (1, 1)
    assert any("unterminated quote" in detail for detail in second.details)
    prose = verify.run_claims("`x:1` — not quoted", cwd=repo)
    assert (prose.cited, prose.bad) == (0, 0)


def test_run_concurrent_records_overlapping_asks(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    run_dir = tmp_path / "run"
    directory_with_agents(run_dir, "w1", "worker", repo, started=100)
    directory_with_agents(run_dir, "w2", "worker", repo, started=190)
    (run_dir / "w2.ask-end").write_text("200\n", encoding="utf-8")
    directory_with_agents(run_dir, "w3", "worker", repo, started=150)
    directory_with_agents(run_dir, "w4", "worker", repo, started=1)
    (run_dir / "w4.ask-end").write_text("2\n", encoding="utf-8")
    alive = lambda name: name == "w3"  # noqa: E731
    others = gates.run_concurrent("w1", run_dir=run_dir, cwd=repo, alive=alive)
    assert others == ["w2", "w3"]
    assert (run_dir / "w1.concurrent").read_text() == "w2\nw3\n"
    alive_none = lambda name: False  # noqa: E731
    assert gates.run_concurrent("w1", run_dir=run_dir, cwd=repo, alive=alive_none) == ["w2"]


def _record_review_ask(
    run_root: Path,
    run_dir: Path,
    *,
    head: str = "a" * 40,
    model: str = "prov/m1",
    name: str = "rva",
    callback: Callable[[gates.ReviewAsk], None] | None = None,
) -> gates.ReviewAsk:
    return gates.record_review_ask(
        name,
        "/repo",
        "main",
        head,
        model,
        run_dir=run_dir,
        run_root=run_root,
        target=f"{name}-379c",
        now=1000,
        callback=callback,
    )


def test_review_gate_atomic_publication_and_cross_run_dir_block(tmp_path: Path) -> None:
    run_root = tmp_path / "cache" / "herdr-delegate"
    first = run_root / "p0"
    second = run_root / "p1"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    (first / "rva.ask-end").write_text("1\n", encoding="utf-8")
    observed: dict[str, object] = {}

    def callback(record: gates.ReviewAsk) -> None:
        observed["id"] = record.id
        observed["ledger"] = (run_root / "reviews.jsonl").read_text(encoding="utf-8")
        observed["start"] = (first / "rva.ask-start").is_file()
        observed["review_id"] = (first / "rva.review-id").read_text(encoding="utf-8").strip()
        observed["ask_end"] = (first / "rva.ask-end").exists()
        descriptor = os.open(run_root / ".review.flock", os.O_RDWR)
        try:
            with pytest.raises(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)

    record = _record_review_ask(run_root, first, model="prov/m1:high", callback=callback)
    assert record.id == "r1"
    assert record.model == "prov/m1"
    assert observed["id"] == "r1"
    assert '"id":"r1"' in str(observed["ledger"])
    assert observed["start"] is True
    assert observed["review_id"] == "r1"
    assert observed["ask_end"] is False
    assert not (first / "rva.ask-end").exists()
    (second / "rva.ask-end").write_text("1\n", encoding="utf-8")
    error = gates.check_review_gate(
        "rva",
        "/repo",
        "main",
        "a" * 40,
        "prov/m1",
        run_root=run_root,
        alive=lambda _rd, _name: True,
    )
    assert error == (
        "cannot ask reviewer rva: model prov/m1 already reviewed /repo at aaaaaaaa (by rva)"
    )


def test_review_gate_rounds(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    first = run_root / "p0"
    second = run_root / "p1"
    first.mkdir(parents=True)
    second.mkdir(parents=True)
    _record_review_ask(run_root, first, head="a" * 40, model="prov/m1")
    _record_review_ask(run_root, second, head="b" * 40, model="prov/m2")
    alive = lambda _rd, _name: True  # noqa: E731
    error = gates.check_review_gate(
        "rva", "/repo", "main", "c" * 40, "prov/m3", run_root=run_root, alive=alive
    )
    assert error is not None and "already has 2 review rounds" in error
    error = gates.check_review_gate(
        "rva", "/repo", "main", "b" * 40, "prov/m3", run_root=run_root, alive=alive
    )
    assert error is not None and "re-review" in error and "rva" in error


def test_review_gate_ignores_historical_skeptic_ledger_records(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = run_root / "p0"
    run_dir.mkdir(parents=True)
    (run_dir / "spec-audit.slot").write_text("skeptic\n", encoding="utf-8")
    _record_review_ask(run_root, run_dir, name="spec-audit", head="a" * 40, model="prov/m1")
    gates.record_review_done("r1", "prov/m1", run_root=run_root)
    assert (
        gates.check_review_gate(
            "rva",
            "/repo",
            "main",
            "a" * 40,
            "prov/m1",
            run_root=run_root,
            alive=lambda _rd, _name: True,
        )
        is None
    )


def test_review_gate_done_model_overrides_ledger(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = run_root / "p0"
    run_dir.mkdir(parents=True)
    _record_review_ask(run_root, run_dir, model="prov/m1")
    gates.record_review_done("r1", "prov/m2:high", run_root=run_root)
    assert (run_root / "review-done" / "r1").read_text() == "prov/m2\n"
    blocked = gates.check_review_gate(
        "rva",
        "/repo",
        "main",
        "a" * 40,
        "prov/m2",
        run_root=run_root,
        alive=lambda _rd, _name: True,
    )
    assert blocked is not None and "model prov/m2 already reviewed" in blocked
    allowed = gates.check_review_gate(
        "rva",
        "/repo",
        "main",
        "a" * 40,
        "prov/m1",
        run_root=run_root,
        alive=lambda _rd, _name: True,
    )
    assert allowed is None


def test_review_gate_ignores_inactive_previous_ask(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = run_root / "p0"
    run_dir.mkdir(parents=True)
    _record_review_ask(run_root, run_dir, model="prov/m1")
    assert (
        gates.check_review_gate(
            "rva",
            "/repo",
            "main",
            "a" * 40,
            "prov/m1",
            run_root=run_root,
            alive=lambda _rd, _name: False,
        )
        is None
    )


def _journal_state(run_dir: Path, name: str) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / f"{name}.role").write_text("worker\n", encoding="utf-8")
    (run_dir / f"{name}.agent").write_text("pi\n", encoding="utf-8")
    (run_dir / f"{name}.model").write_text("prov/m1\n", encoding="utf-8")
    (run_dir / f"{name}.out").write_text(f"{run_dir}/{name}-01.md\n", encoding="utf-8")
    (run_dir / f"{name}-01.md").write_text("did it\nSTATUS: done\n", encoding="utf-8")
    (run_dir / f"{name}.check").write_text("test -f x", encoding="utf-8")
    (run_dir / f"{name}.check-exit").write_text("0\n", encoding="utf-8")
    (run_dir / f"{name}.scope").write_text("src/\n", encoding="utf-8")
    (run_dir / f"{name}.changed").write_text("src/a.py\n", encoding="utf-8")
    (run_dir / f"{name}.outside").write_text("", encoding="utf-8")
    (run_dir / f"{name}.concurrent").write_text("w2\n", encoding="utf-8")
    return run_dir


def test_journal_ask_worker_has_null_claims(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    now = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    event = journal.journal_ask(
        "w1",
        None,
        run_dir=run_dir,
        run_root=run_root,
        reply="did it\nSTATUS: done\nnoise",
        now=now,
    )
    assert event["event"] == "ask"
    assert event["ts"] == "2025-01-02T03:04:05+0200"
    assert event["status"] == "STATUS: done"
    assert event["claims"] is None
    assert "claims" in event
    assert event["check_exit"] == "0"
    assert event["outside_scope"] == []
    assert event["scope"] == ["src/"]
    assert event["changed"] == ["src/a.py"]
    assert event["concurrent"] == ["w2"]
    assert event["models"] == ["prov/m1"]
    assert event["red_exit"] is None
    assert event["brief"] == f"{run_dir}/w1-01.brief"
    assert event["payload"] == f"{run_dir}/w1-01.md"
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line == event
    assert line["red_exit"] is None


def test_journal_ask_records_timing_and_provider_errors(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    (run_dir / "w1.ask-start").write_text("1700000001\n", encoding="utf-8")
    (run_dir / "w1.submit-ts").write_text("1700000000\n", encoding="utf-8")
    (run_dir / "w1.reply-ts").write_text("1700000045\n", encoding="utf-8")
    errors = ["429 Too Many Requests\nRetry-After: 30"]
    (run_dir / "w1.provider-errors").write_text(
        json.dumps(errors, separators=(",", ":"), ensure_ascii=False) + "\n", encoding="utf-8"
    )
    now = datetime.fromtimestamp(1700000060, tz=timezone.utc)
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root, now=now)
    assert event["submit_ts"] == 1700000000
    assert event["reply_ts"] == 1700000045
    assert event["gate_end_ts"] == 1700000060
    assert event["provider_errors"] == errors
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line == event

    for suffix in ("ask-start", "submit-ts", "reply-ts", "provider-errors"):
        (run_dir / f"w1.{suffix}").unlink()
    absent = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root, now=now)
    assert absent["submit_ts"] is None
    assert absent["reply_ts"] is None
    assert absent["gate_end_ts"] == 1700000060
    assert absent["provider_errors"] == []

    (run_dir / "w1.provider-errors").write_text("legacy\ntwo\n", encoding="utf-8")
    legacy = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root, now=now)
    assert legacy["provider_errors"] == ["legacy", "two"]


def test_journal_ask_records_exact_model_and_gate_seconds(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    (run_dir / "w1.submit-ts").write_text("1700000000\n", encoding="utf-8")
    (run_dir / "w1.reply-ts").write_text("1700000045\n", encoding="utf-8")
    (run_dir / "w1.model-s").write_text("42\n", encoding="utf-8")
    (run_dir / "w1.gates-s").write_text("0\n", encoding="utf-8")
    now = datetime.fromtimestamp(1700000060, tz=timezone.utc)
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root, now=now)
    assert event["model_s"] == 42
    assert event["gates_s"] == 0
    assert event["submit_ts"] == 1700000000
    assert event["reply_ts"] == 1700000045
    assert event["gate_end_ts"] == 1700000060
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line == event
    assert line["model_s"] == 42
    assert line["gates_s"] == 0

    (run_dir / "w1.model-s").unlink()
    (run_dir / "w1.gates-s").unlink()
    absent = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root, now=now)
    assert absent["model_s"] is None
    assert absent["gates_s"] is None


def test_journal_ask_scout_claims_and_red_exit(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "sc")
    (run_dir / "sc.role").write_text("scout\n", encoding="utf-8")
    (run_dir / "sc.tried").write_text("prov/m0\n", encoding="utf-8")
    (run_dir / "sc.tried-errors").write_text("boom\nbang\n", encoding="utf-8")
    (run_dir / "sc.red-exit").write_text("2\n", encoding="utf-8")
    claims = verify.Claims(cited=1, bad=0, absent=0, found=0)
    event = journal.journal_ask("sc", claims, run_dir=run_dir, run_root=run_root)
    assert event["claims"] == {"cited": 1, "bad": 0, "absent": 0, "found": 0}
    assert event["red_exit"] == 2
    assert event["models"] == ["prov/m0", "prov/m1"]
    assert event["fallback_errors"] == ["boom", "bang"]
    assert event["role"] == "scout"


def test_invalid_brief_hint_uses_brief_skill_wording() -> None:
    missing = VALID_BRIEF.replace("Traps:\n- none — fixture\n", "")
    with pytest.raises(HdError) as raised:
        brief.validate_worker_brief(missing, brief.extract_check(VALID_BRIEF))
    message = str(raised.value)
    assert brief.FIX_BRIEF_HINT == "Fix the brief per the brief skill."
    assert "Fix the brief per the brief skill." in message
    assert "skills/brief/SKILL.md" not in message


def test_journal_ask_temp_config_includes_config_when_hd_config_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = tmp_path / "cfg.json"
    monkeypatch.setenv("HD_CONFIG", str(cfg))
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert event["config"] == str(cfg)
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["config"] == str(cfg)


def test_journal_ask_surrogate_hd_config_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = os.fsdecode(b"/tmp/bad\xffcfg.json")
    monkeypatch.setenv("HD_CONFIG", bad)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert "config" in event
    expected = os.fsencode(bad).decode("utf-8", "backslashreplace")
    assert event["config"] == expected
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["config"] == expected


def test_journal_ask_empty_hd_config_includes_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HD_CONFIG", "")
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert event["config"] == str(hd_config.config_path())
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line["config"] == event["config"]
    monkeypatch.delenv("HD_CONFIG")
    unset_event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert "config" not in unset_event


def test_journal_ask_omits_config_when_hd_config_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HD_CONFIG", raising=False)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert "config" not in event


def test_journal_note_appends_note_event(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_note("w1", "hello", run_dir=run_dir, run_root=run_root)
    assert event["event"] == "note"
    assert event["text"] == "hello"
    assert event["brief"] == f"{run_dir}/w1-01.brief"
    line = json.loads((run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert line == event


def test_journal_friction_appends_a_compact_event_with_explicit_cwd(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    run_root = tmp_path / "root"
    now = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    event = journal.journal_friction(
        "gate blocked trivial edit", run_root=run_root, cwd=repo, now=now
    )
    assert event["event"] == "friction"
    assert event["text"] == "gate blocked trivial edit"
    assert event["project"] == str(repo)
    assert event["ts"] == "2025-01-02T03:04:05+0200"
    assert "name" not in event
    raw = (run_root / "journal.jsonl").read_text(encoding="utf-8")
    assert '"event": ' not in raw
    assert json.loads(raw.splitlines()[-1]) == event


def test_journal_rejected_appends_a_compact_event_from_run_state(tmp_path: Path) -> None:
    repo = init_repo(tmp_path)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    (run_dir / "w1.cwd").write_text(f"{repo}\n", encoding="utf-8")
    now = datetime(2025, 1, 2, 3, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    event = journal.journal_rejected(
        "w1",
        "worker_brief",
        ["  missing Scope:  ", "", " Check: stub "],
        run_dir=run_dir,
        run_root=run_root,
        now=now,
    )
    assert event["event"] == "rejected"
    assert event["ts"] == "2025-01-02T03:04:05+0200"
    assert event["project"] == str(repo)
    assert event["name"] == "w1"
    assert event["role"] == "worker"
    assert event["agent"] == "pi"
    assert event["model"] == "prov/m1"
    assert event["kind"] == "worker_brief"
    assert event["reasons"] == ["missing Scope:", "Check: stub"]
    raw = (run_root / "journal.jsonl").read_text(encoding="utf-8")
    assert '"event": ' not in raw
    assert json.loads(raw.splitlines()[-1]) == event


def test_journal_rejected_empty_overrides_fall_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = init_repo(tmp_path)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    (run_dir / "w1.cwd").write_text(f"{repo}\n", encoding="utf-8")
    event = journal.journal_rejected(
        "w1",
        "worker_brief",
        ["gated"],
        run_dir=run_dir,
        run_root=run_root,
        role="",
        cwd="",
    )
    assert event["role"] == "worker"
    assert event["project"] == str(repo)

    (run_dir / "w1.cwd").unlink()
    monkeypatch.chdir(tmp_path)
    fallback = journal.journal_rejected(
        "w1",
        "worker_brief",
        ["gated"],
        run_dir=run_dir,
        run_root=run_root,
        role="",
        cwd="",
    )
    assert fallback["role"] == "worker"
    assert fallback["project"] == str(tmp_path)


@contextlib.contextmanager
def _held_journal_lock(run_root: Path) -> Iterator[None]:
    run_root.mkdir(parents=True, exist_ok=True)
    fd = os.open(run_root / ".journal.flock", os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _repo_with_feat_worktree(tmp_path: Path) -> tuple[Path, Path]:
    repo = init_repo(tmp_path)
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    commit(repo, "init")
    worktree = tmp_path / "wt"
    git(repo, "worktree", "add", "-q", "-b", "feat", str(worktree))
    return repo, worktree


def _clear_session_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable in ("HD_SESSION", "HC_TERMINAL_ID", "HERDR_PANE_ID"):
        monkeypatch.delenv(variable, raising=False)


def test_git_common_root_and_branch(tmp_path: Path) -> None:
    repo, worktree = _repo_with_feat_worktree(tmp_path)
    assert gitops.git_common_root(worktree) == repo
    assert gitops.git_branch(worktree) == "feat"
    plain = tmp_path / "plain"
    plain.mkdir()
    assert gitops.git_common_root(plain) is None
    assert gitops.git_branch(plain) == ""
    git(worktree, "checkout", "-q", "--detach", "HEAD")
    assert gitops.git_branch(worktree) == ""


def test_journal_rejected_never_opens_review_id(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "rv")
    review_id_path = run_dir / "rv.review-id"
    review_id_path.write_bytes(b"\xff")
    opened: list[str] = []
    active = [True]

    def audit(event: str, args: tuple[Any, ...]) -> None:
        if active[0] and event == "open" and args and "review-id" in str(args[0]):
            opened.append(str(args[0]))

    sys.addaudithook(audit)
    try:
        event = journal.journal_rejected(
            "rv", "review_gate", ["bad brief"], run_dir=run_dir, run_root=run_root
        )
    finally:
        active[0] = False
    assert event["review_id"] == ""
    assert opened == []
    assert review_id_path.read_bytes() == b"\xff"


def test_file_lock_cancel_after_flock_releases_lock(tmp_path: Path) -> None:
    lock_file = tmp_path / ".journal.flock"
    calls = 0

    def check_cancel() -> None:
        nonlocal calls
        calls += 1
        if calls >= 2:
            raise SystemExit(130)

    lock = locks.FileLock(lock_file, "busy", 5.0)
    with pytest.raises(SystemExit) as raised:
        lock.acquire(check_cancel=check_cancel)
    assert raised.value.code == 130
    started = time.monotonic()
    follow_up = locks.FileLock(lock_file, "busy", 1.0)
    follow_up.acquire()
    follow_up.release()
    assert time.monotonic() - started < 0.5


def test_journal_rejected_raises_timeout_under_held_journal_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(locks, "JOURNAL_TIMEOUT_S", 0.2)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    with _held_journal_lock(run_root), pytest.raises(TimeoutError) as raised:
        journal.journal_rejected("w1", "worker_brief", ["bad"], run_dir=run_dir, run_root=run_root)
    assert isinstance(raised.value, OSError)


def test_log_rejected_preserves_refusal_under_held_journal_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(locks, "JOURNAL_TIMEOUT_S", 0.2)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    with _held_journal_lock(run_root):
        hd_ask._log_rejected(
            "w1",
            "worker_brief",
            ["bad"],
            run_dir=run_dir,
            run_root=run_root,
            role="worker",
        )
    assert "hd: warning: failed to record rejection in journal:" in capsys.readouterr().err


def test_journal_ask_warns_and_returns_under_held_journal_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(locks, "JOURNAL_TIMEOUT_S", 0.2)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    with _held_journal_lock(run_root):
        event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert event["event"] == "ask"
    assert event["v"] == 2
    assert "hd: warning: failed to append ask to journal:" in capsys.readouterr().err
    assert not (run_root / "journal.jsonl").exists()


def test_journal_v2_envelope_all_builders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, worktree = _repo_with_feat_worktree(tmp_path)
    monkeypatch.setenv("HD_HOST", "pc-test")
    monkeypatch.delenv("HD_SESSION", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.setenv("HC_TERMINAL_ID", "test")
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "sessions" / "hc_test", "rv")
    (run_dir / "rv.cwd").write_text(f"{worktree}\n", encoding="utf-8")
    (run_dir / "rv.slot").write_text("worker\n", encoding="utf-8")
    (run_dir / "rv.thinking").write_text("high\n", encoding="utf-8")
    (run_dir / "rv.review-id").write_text("r1\n", encoding="utf-8")
    events = [
        journal.journal_ask("rv", None, run_dir=run_dir, run_root=run_root),
        journal.journal_note("rv", "hello", run_dir=run_dir, run_root=run_root),
        journal.journal_friction("slow gate", run_root=run_root, cwd=worktree),
        journal.journal_rejected("rv", "worker_brief", ["bad"], run_dir=run_dir, run_root=run_root),
    ]
    assert len({event["event_id"] for event in events}) == 4
    for event in events:
        assert event["v"] == 2
        assert len(event["event_id"]) == 32
        assert all(char in "0123456789abcdef" for char in event["event_id"])
        assert event["host"] == "pc-test"
        assert event["lead_session"] == "hc_test"
        assert event["repo_root"] == str(repo)
        assert event["branch"] == "feat"
    for event in events[:2]:
        assert event["harness"] == "pi_rpc"
        assert event["slot"] == "worker"
        assert event["thinking"] == "high"
        assert event["review_id"] == "r1"
    assert events[2]["event"] == "friction"
    assert events[3]["review_id"] == ""
    assert events[3]["harness"] == "pi_rpc"
    assert (run_dir / "rv.review-id").read_text(encoding="utf-8").strip() == "r1"
    lines = [
        json.loads(line)
        for line in (run_root / "journal.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert lines == events


def test_journal_lead_session_empty_for_non_sessions_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_session_env(monkeypatch)
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_ask("w1", None, run_dir=run_dir, run_root=run_root)
    assert event["lead_session"] == ""


def test_journal_friction_trap_non_sessions_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_session_env(monkeypatch)
    run_root = tmp_path / "root"
    run_root.mkdir(parents=True)
    event = journal.journal_friction("x", run_root=run_root, cwd=tmp_path)
    assert event["event"] == "friction"
    assert event["lead_session"] == ""
    assert "name" not in event
    assert "kind" not in event
    raw = (run_root / "journal.jsonl").read_text(encoding="utf-8")
    assert '"event": ' not in raw
    assert json.loads(raw.splitlines()[-1]) == event


def test_journal_ask_strips_status_whitespace(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = _journal_state(run_root / "p0", "w1")
    event = journal.journal_ask(
        "w1",
        None,
        run_dir=run_dir,
        run_root=run_root,
        reply="SUMMARY: ok\n  STATUS: done  \n",
    )
    assert event["status"] == "STATUS: done"


def test_record_review_ask_gate_rejection_publishes_nothing(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dir = run_root / "p0"
    with pytest.raises(HdError, match="review refused by gate"):
        gates.record_review_ask(
            "rva",
            "/repo",
            "main",
            "a" * 40,
            "prov/m1",
            run_dir=run_dir,
            run_root=run_root,
            target="rva-379c",
            gate=lambda: "review refused by gate",
        )
    assert not (run_root / "reviews.jsonl").exists()
    assert not (run_root / "review-seq").exists()
    assert not (run_dir / "rva.review-id").exists()
    assert not (run_dir / "rva.ask-start").exists()


def test_review_admission_gate_is_atomic_across_threads(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    run_dirs = [run_root / "p0", run_root / "p1"]
    barrier = threading.Barrier(2)
    results: list[gates.ReviewAsk | HdError] = []
    results_lock = threading.Lock()

    def gate() -> str | None:
        return gates.check_review_gate(
            "rva",
            "/repo",
            "main",
            "a" * 40,
            "prov/m1",
            run_root=run_root,
            alive=lambda _rd, _name: True,
        )

    def attempt(run_dir: Path) -> None:
        barrier.wait(timeout=5)
        try:
            record = gates.record_review_ask(
                "rva",
                "/repo",
                "main",
                "a" * 40,
                "prov/m1",
                run_dir=run_dir,
                run_root=run_root,
                target="rva-379c",
                now=1000,
                gate=gate,
            )
        except HdError as error:
            with results_lock:
                results.append(error)
        else:
            with results_lock:
                results.append(record)

    threads = [threading.Thread(target=attempt, args=(run_dir,)) for run_dir in run_dirs]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
        assert not thread.is_alive()
    winners = [result for result in results if isinstance(result, gates.ReviewAsk)]
    losers = [result for result in results if isinstance(result, HdError)]
    assert len(winners) == 1
    assert len(losers) == 1
    assert "already reviewed" in str(losers[0])
    ledger = (run_root / "reviews.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(ledger) == 1
    assert (run_root / "review-seq").read_text(encoding="utf-8") == "1\n"
    winner = winners[0]
    for run_dir in run_dirs:
        published = (run_dir / "rva.review-id").is_file()
        assert published is (str(run_dir) == winner.rd)


def test_scope_invalid_bash_range_never_matches() -> None:
    assert verify.scope_pattern_matches("z", "[z-a]") is False
    assert verify.scope_pattern_matches("a", "[z-a]") is False
    assert verify.scope_pattern_matches("-", "[z-a]") is False
    assert verify.scope_matches(["z", "a"], ["[z-a]"]) == ["z", "a"]
    assert verify.scope_pattern_matches("neg/y.txt", "neg/[^x].txt")
    assert not verify.scope_pattern_matches("neg/x.txt", "neg/[^x].txt")
    assert verify.scope_pattern_matches("neg/y.txt", "neg/[!x].txt")
    assert not verify.scope_pattern_matches("neg/x.txt", "neg/[!x].txt")


CHECK_SCRIPT = """
import sys
from hdlib.verify import run_check
run_check(sys.argv[1], cwd=sys.argv[2], run_dir=sys.argv[3], name="w1", timeout_s=60)
"""


def test_run_check_sigterm_kills_process_group_and_records_124(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    run_dir = tmp_path / "state"
    run_dir.mkdir()
    skill_dir = Path(__file__).resolve().parents[1]
    environment = dict(os.environ)
    existing = environment.get("PYTHONPATH")
    environment["PYTHONPATH"] = f"{skill_dir}{os.pathsep}{existing}" if existing else str(skill_dir)
    command = (
        "echo $$ > child.pid; "
        "( sleep 3 && printf x > marker.txt ) & "
        "echo $! > grandchild.pid; "
        "echo ready > ready.txt; "
        "sleep 60"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", CHECK_SCRIPT, command, str(work), str(run_dir)],
        env=environment,
    )
    try:
        deadline = time.monotonic() + 10
        while not (work / "ready.txt").exists():
            if process.poll() is not None:
                pytest.fail(f"run_check helper exited early: {process.returncode}")
            if time.monotonic() > deadline:
                pytest.fail("run_check helper never started its command")
            time.sleep(0.01)
        child = int((work / "child.pid").read_text(encoding="utf-8"))
        grandchild = int((work / "grandchild.pid").read_text(encoding="utf-8"))
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=10) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    assert (run_dir / "w1.check-exit").read_text(encoding="utf-8") == "124\n"
    time.sleep(3.5)
    assert not (work / "marker.txt").exists()
    assert not pid_alive(child)
    assert not pid_alive(grandchild)


def test_run_check_restores_preexisting_signal_handlers(tmp_path: Path) -> None:
    signals = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)

    def custom(signum: int, frame: object) -> None:
        pass

    saved = {signum: signal.getsignal(signum) for signum in signals}
    try:
        for signum in signals:
            signal.signal(signum, custom)
        rc, _ = verify.run_check("true", cwd=tmp_path)
        assert rc == 0
        for signum in signals:
            assert signal.getsignal(signum) is custom
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)


def test_review_gate_probes_previous_session_dir(tmp_path: Path) -> None:
    run_root = tmp_path / "root"
    session_a = run_root / "sessions" / "s_a"
    session_b = run_root / "sessions" / "s_b"
    session_a.mkdir(parents=True)
    session_b.mkdir(parents=True)
    _record_review_ask(run_root, session_a, name="x", head="a" * 40, model="prov/m1")

    def alive_only_in_a(run_dir: Path, name: str) -> bool:
        return run_dir == session_a and name == "x"

    blocked = gates.check_review_gate(
        "y",
        "/repo",
        "main",
        "a" * 40,
        "prov/m1",
        run_root=run_root,
        alive=alive_only_in_a,
    )
    assert blocked is not None and "already reviewed" in blocked

    def alive_only_in_b_wrong_dir(run_dir: Path, name: str) -> bool:
        return run_dir == session_b and name == "x"

    allowed = gates.check_review_gate(
        "y",
        "/repo",
        "main",
        "a" * 40,
        "prov/m1",
        run_root=run_root,
        alive=alive_only_in_b_wrong_dir,
    )
    assert allowed is None


def test_run_red_deadline_spans_green_and_red_phases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: list[tuple[float, float]] = []
    original_run_check = verify.run_check

    def run_check_spy(
        check: str,
        *,
        cwd: str | Path,
        timeout_s: float,
        **kwargs: Any,
    ) -> tuple[int, str]:
        spy_started = time.monotonic()
        try:
            return original_run_check(check, cwd=cwd, timeout_s=timeout_s, **kwargs)
        finally:
            recorded.append((timeout_s, time.monotonic() - spy_started))

    monkeypatch.setattr(verify, "run_check", run_check_spy)
    repo, base, red = _red_fixture(tmp_path)
    out_path = tmp_path / "state" / "w1.red-out"
    exit_path = tmp_path / "state" / "w1.red-exit"
    deadline = time.monotonic() + 1.2
    started = time.monotonic()
    rc = verify.run_red(
        "if grep -qx worker src/impl.txt; then sleep 0.15; else sleep 5; fi",
        cwd=repo,
        red=red,
        base=base,
        changed=["tests/check.sh", "src/impl.txt"],
        check_exit=0,
        done=True,
        must_pass_green=True,
        deadline=deadline,
        out_path=out_path,
        exit_path=exit_path,
    )
    elapsed = time.monotonic() - started
    # Green (0.15s) passes quickly; red (sleep 5) is killed at the shared
    # 1.2s deadline, not a fresh budget.
    assert rc == 124
    assert elapsed < 2.5
    assert len(recorded) == 2
    assert recorded[1][0] < recorded[0][0]
    assert recorded[1][0] <= recorded[0][0] - recorded[0][1] + 0.05
    assert (repo / "src" / "impl.txt").read_text(encoding="utf-8") == "worker\n"
    assert not red.exists()


def test_run_red_expired_deadline_before_green(tmp_path: Path) -> None:
    repo, base, red = _red_fixture(tmp_path)
    with pytest.raises(TimeoutError):
        verify.run_red(
            "true",
            cwd=repo,
            red=red,
            base=base,
            changed=["tests/check.sh", "src/impl.txt"],
            check_exit=0,
            done=True,
            must_pass_green=True,
            deadline=time.monotonic() - 1,
        )
    assert not red.exists()
    assert (repo / "src" / "impl.txt").read_text(encoding="utf-8") == "worker\n"
