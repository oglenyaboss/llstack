from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from retrolib import git_gh, schema

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

BASE = datetime(2024, 1, 1, tzinfo=timezone.utc)


def iso_at(day: int, hour: int = 0) -> str:
    moment = BASE + timedelta(days=day, hours=hour)
    return moment.isoformat().replace("+00:00", "Z")


def _git_env(day: int, hour: int = 0) -> dict[str, str]:
    env = dict(os.environ)
    stamp = iso_at(day, hour)
    env["GIT_AUTHOR_DATE"] = stamp
    env["GIT_COMMITTER_DATE"] = stamp
    return env


def _run_git(repo: Path, *args: str, day: int | None = None) -> None:
    env = _git_env(day) if day is not None else dict(os.environ)
    subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    )


def _init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main", str(path)],
        check=True,
        capture_output=True,
        text=True,
    )
    _run_git(path, "config", "user.email", "test@example.invalid")
    _run_git(path, "config", "user.name", "Test")
    _run_git(path, "config", "commit.gpgsign", "false")
    return path


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _commit(repo: Path, subject: str, day: int, hour: int = 0) -> None:
    _run_git(repo, "add", "-A")
    env = _git_env(day, hour)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", subject],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(repo),
    )


def _db() -> sqlite3.Connection:
    return schema.init_db(sqlite3.connect(":memory:"))


def test_collect_git_all_branches_and_empty_repo(tmp_path: Path) -> None:
    root = tmp_path / "root"
    repo = _init_repo(root / "repo")
    _write(repo / "src" / "app.py", "a = 1\n")
    _commit(repo, "initial main", 0)
    _run_git(repo, "branch", "epic/a")
    _write(repo / "src" / "main.py", "main = True\n")
    _commit(repo, "main work", 1)
    _run_git(repo, "checkout", "epic/a")
    _write(repo / "src" / "epic.py", "epic = True\n")
    _commit(repo, "epic work", 1, hour=1)
    _run_git(repo, "checkout", "main")

    empty = _init_repo(root / "empty")

    conn = _db()
    try:
        git_gh.collect_git(conn, [root], iso_at(0), iso_at(2), as_of=iso_at(2))
        subjects = {row[0] for row in conn.execute("SELECT subject FROM git_commits").fetchall()}
        assert "main work" in subjects
        assert "epic work" in subjects
        checkout_rows = conn.execute(
            "SELECT repo_key, repo_path FROM repo_checkouts ORDER BY repo_key"
        ).fetchall()
        checkout_map = {row[0]: row[1] for row in checkout_rows}
        assert checkout_map["repo"] == str(repo)
        assert checkout_map["empty"] == str(empty)
        commit_row = conn.execute(
            "SELECT repo_key, is_revert, changed_files_json, added_lines FROM git_commits "
            "WHERE subject = 'main work'"
        ).fetchone()
        assert commit_row is not None
        assert commit_row[0] == "repo"
        assert commit_row[1] == 0
        assert json.loads(commit_row[2]) == ["src/main.py"]
        assert commit_row[3] == 1
    finally:
        conn.close()


def _completed(
    stdout: str, returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["gh"], returncode=returncode, stdout=stdout, stderr=stderr
    )


def test_collect_github_stores_prs_issues_and_events() -> None:
    prs = [
        {
            "number": 10,
            "title": "Add app",
            "state": "MERGED",
            "author": {"login": "dev"},
            "headRefName": "feat/app",
            "baseRefName": "main",
            "mergeCommit": {"oid": "merge10"},
            "commits": [{"oid": "c10"}],
            "files": [{"path": "src/app.py"}],
            "closingIssuesReferences": [{"number": 5}],
            "labels": [{"name": "enhancement"}],
            "reviews": [{"author": {"login": "rev"}}, {"author": {"login": "rev2"}}],
            "createdAt": iso_at(1),
            "mergedAt": iso_at(2),
            "closedAt": iso_at(2),
            "updatedAt": iso_at(2),
            "url": "https://example.invalid/pr/10",
        },
        {
            "number": 11,
            "title": "Abandoned",
            "state": "CLOSED",
            "author": {"login": "dev"},
            "headRefName": "feat/old",
            "baseRefName": "main",
            "mergeCommit": None,
            "commits": [{"oid": "c11"}],
            "files": [{"path": "src/old.py"}],
            "closingIssuesReferences": [],
            "labels": [],
            "reviews": [],
            "createdAt": iso_at(1),
            "mergedAt": None,
            "closedAt": iso_at(3),
            "updatedAt": iso_at(3),
            "url": "https://example.invalid/pr/11",
        },
    ]
    issues = [
        {
            "number": 12,
            "title": "Bug",
            "state": "OPEN",
            "author": {"login": "dev"},
            "labels": [{"name": "bug"}],
            "createdAt": iso_at(1),
            "updatedAt": iso_at(4),
            "closedAt": None,
            "url": "https://example.invalid/issues/12",
        }
    ]

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "list" in argv:
            return _completed(json.dumps(prs))
        if "issue" in argv and "list" in argv:
            return _completed(json.dumps(issues))
        if "api" in argv:
            joined = " ".join(argv)
            if "/issues/10/events" in joined:
                return _completed(
                    json.dumps(
                        [
                            {
                                "event": "labeled",
                                "label": {"name": "rework"},
                                "created_at": iso_at(3),
                            },
                            {
                                "event": "unlabeled",
                                "label": {"name": "rework"},
                                "created_at": iso_at(3, hour=1),
                            },
                        ]
                    )
                )
            if "/issues/12/events" in joined:
                return _completed(json.dumps([{"event": "reopened", "created_at": iso_at(4)}]))
            return _completed("[]")
        return _completed("")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(10), runner=fake)
        pr10 = conn.execute(
            "SELECT state, merge_commit_sha, changed_files_json, closing_issues_json, "
            "labels_json, review_count, commit_shas_json, rework_label_events_json "
            "FROM gh_prs WHERE number = 10"
        ).fetchone()
        assert pr10 is not None
        assert pr10[0] == "merged"
        assert pr10[1] == "merge10"
        assert json.loads(pr10[2]) == ["src/app.py"]
        assert json.loads(pr10[3]) == [5]
        assert json.loads(pr10[4]) == ["enhancement"]
        assert pr10[5] == 2
        assert json.loads(pr10[6]) == ["c10"]
        rework_events = json.loads(pr10[7])
        assert any(event["label"] == "rework" for event in rework_events)
        pr11 = conn.execute(
            "SELECT state, merge_commit_sha, closed_at FROM gh_prs WHERE number = 11"
        ).fetchone()
        assert pr11 is not None
        assert pr11[0] == "closed"
        assert pr11[1] == ""
        issue = conn.execute(
            "SELECT reopened_events_json FROM gh_issues WHERE number = 12"
        ).fetchone()
        assert issue is not None
        assert json.loads(issue[0])
        assert json.loads(issue[0])[0]["event"] == "reopened"
        source = conn.execute("SELECT status FROM sources WHERE source = 'github'").fetchone()
        assert source is not None
        assert source[0] == "ok"
    finally:
        conn.close()


def test_collect_github_missing_gh_records_missing() -> None:
    def missing(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return _completed("", returncode=127, stderr="gh: command not found")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(10), runner=missing)
        source = conn.execute("SELECT status FROM sources WHERE source = 'github'").fetchone()
        assert source is not None
        assert source[0] == "missing"
        assert conn.execute("SELECT COUNT(*) FROM gh_prs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM gh_issues").fetchone()[0] == 0
    finally:
        conn.close()


def _keep_rate_repo(tmp_path: Path) -> Path:
    repo = _init_repo(tmp_path / "keeprate")
    _write(repo / "src" / "app.py", "orig1\norig2\norig3\norig4\norig5\n")
    _commit(repo, "initial", -1)
    _run_git(repo, "branch", "sibling")

    _write(
        repo / "src" / "app.py",
        "orig1\norig2\norig3\norig4\norig5\n" + "".join(f"a{i}\n" for i in range(1, 11)),
    )
    _write(repo / "uv.lock", "".join(f"lock-{i}\n" for i in range(500)))
    _commit(repo, "A cohort", 0)

    _write(
        repo / "src" / "app.py",
        "orig1\norig2\norig3\norig4\norig5\n"
        + "".join(f"b{i}\n" for i in range(1, 5))
        + "".join(f"a{i}\n" for i in range(5, 11)),
    )
    _write(repo / "uv.lock", "".join(f"lock2-{i}\n" for i in range(500)))
    _commit(repo, "B replace", 2)

    _write(
        repo / "src" / "app.py",
        "orig1\norig2\norig3\norig4\norig5\n"
        + "".join(f"b{i}\n" for i in range(1, 5))
        + "".join(f"a{i}\n" for i in range(7, 11)),
    )
    _commit(repo, "C delete", 10)

    _run_git(repo, "checkout", "sibling")
    _write(repo / "src" / "app.py", "")
    _commit(repo, "D sibling deletes", 1)
    _run_git(repo, "checkout", "main")
    return repo


def test_keep_rate_from_db_ancestry_and_maturity(tmp_path: Path) -> None:
    repo = _keep_rate_repo(tmp_path)
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(1), as_of=iso_at(16))
        result = git_gh.compute_keep_rate_from_db(conn, iso_at(0), iso_at(1), as_of=iso_at(16))
        assert result["keep_rate_7d_pct"] == pytest.approx(60.0)
        assert result["keep_rate_14d_pct"] == pytest.approx(40.0)
        assert result["mature_7d_added"] == 10
        assert result["mature_14d_added"] == 10
        assert result["immature_7d_commits"] == 0
        assert result["immature_14d_commits"] == 0

        early = git_gh.compute_keep_rate_from_db(conn, iso_at(0), iso_at(1), as_of=iso_at(5))
        assert early["keep_rate_7d_pct"] is None
        assert early["immature_7d_commits"] == 1
    finally:
        conn.close()


def test_keep_rate_zero_non_generated_added_is_none(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "lockonly")
    _write(repo / "uv.lock", "".join(f"lock-{i}\n" for i in range(20)))
    _commit(repo, "lock only", 0)
    result = git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of=iso_at(16))
    assert result["keep_rate_7d_pct"] is None
    assert result["keep_rate_14d_pct"] is None
    assert result["mature_7d_added"] == 0
    assert result["mature_14d_added"] == 0


def test_compute_keep_rate_from_db_missing_checkout() -> None:
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO repo_checkouts (repo_key, repo_path, updated_at) VALUES (?, ?, ?)",
            ("gone", "/definitely/missing/checkout", iso_at(0)),
        )
        conn.commit()
        result = git_gh.compute_keep_rate_from_db(conn, iso_at(0), iso_at(1), as_of=iso_at(16))
        assert result["keep_rate_7d_pct"] is None
        assert result["status"] == "checkout_missing"
    finally:
        conn.close()


def test_find_implicit_rework_candidates() -> None:
    conn = _db()
    try:
        repo_key = "org/repo"
        conn.execute(
            "INSERT INTO gh_prs (repo_key, number, title, state, merge_commit_sha, "
            "changed_files_json, closing_issues_json, labels_json, created_at, updated_at, "
            "merged_at, closed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo_key,
                10,
                "Merged feature",
                "merged",
                "merge10",
                json.dumps(["src/app.py"]),
                json.dumps([7]),
                json.dumps([]),
                iso_at(1),
                iso_at(2),
                iso_at(2),
                iso_at(2),
            ),
        )
        conn.execute(
            "INSERT INTO gh_prs (repo_key, number, title, state, changed_files_json, "
            "closing_issues_json, labels_json, created_at, updated_at, closed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo_key,
                11,
                "Closed feature",
                "closed",
                json.dumps(["src/old.py"]),
                json.dumps([]),
                json.dumps([]),
                iso_at(2),
                iso_at(3),
                iso_at(3),
            ),
        )
        conn.execute(
            "INSERT INTO gh_prs (repo_key, number, title, state, changed_files_json, "
            "closing_issues_json, labels_json, created_at, updated_at, closed_at, "
            "rework_label_events_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo_key,
                13,
                "Rework feature",
                "open",
                json.dumps(["src/rework.py"]),
                json.dumps([]),
                json.dumps([]),
                iso_at(2),
                iso_at(4),
                "",
                json.dumps(
                    [
                        {"event": "labeled", "label": "rework", "created_at": iso_at(3)},
                        {"event": "unlabeled", "label": "rework", "created_at": iso_at(3, hour=1)},
                    ]
                ),
            ),
        )
        conn.execute(
            "INSERT INTO gh_issues (repo_key, number, title, state, labels_json, created_at, "
            "updated_at, reopened_events_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                repo_key,
                12,
                "Reopened bug",
                "open",
                json.dumps([]),
                iso_at(1),
                iso_at(4),
                json.dumps([{"event": "reopened", "created_at": iso_at(4)}]),
            ),
        )
        commits = [
            ("fixsha", iso_at(2, hour=12), "fix: handle null in app", 0, ["src/app.py"]),
            ("featsha", iso_at(2, hour=13), "feat: add undo button", 0, ["src/app.py"]),
            ("revertsha", iso_at(5), 'Revert "feat: x"', 1, ["src/other.py"]),
        ]
        for sha, ts_text, subject, is_revert, files in commits:
            conn.execute(
                "INSERT INTO git_commits (repo_key, sha, ts, subject, is_revert, "
                "changed_files_json) VALUES (?, ?, ?, ?, ?, ?)",
                (repo_key, sha, ts_text, subject, is_revert, json.dumps(files)),
            )
        conn.commit()

        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(10))
        by_kind: dict[str, list[dict[str, Any]]] = {}
        for candidate in candidates:
            by_kind.setdefault(str(candidate["kind"]), []).append(candidate)

        post_merge = by_kind.get("post_merge_fix_72h", [])
        assert len(post_merge) == 1
        assert post_merge[0]["evidence_ids"] == ["pr:org/repo#10", "commit:fixsha"]
        assert all("commit:featsha" not in candidate["evidence_ids"] for candidate in candidates)
        assert "pr:org/repo#11" in by_kind["closed_unmerged_pr"][0]["evidence_ids"]
        assert "issue:org/repo#12" in by_kind["reopened_issue"][0]["evidence_ids"]
        assert "pr:org/repo#13" in by_kind["rework_label_episode"][0]["evidence_ids"]
        assert "commit:revertsha" in by_kind["revert_commit"][0]["evidence_ids"]

        second = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(10))
        assert candidates == second
    finally:
        conn.close()


def test_redaction_covers_git_pr_issue_titles_and_summaries(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "redactrepo")
    _run_git(repo, "remote", "add", "origin", "https://github.com/org/repo.git")
    _write(repo / "src" / "app.py", "a = 1\n")
    _commit(repo, "fix: token=canaryToken", 1)

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 5,
                            "title": "token=canaryToken",
                            "state": "MERGED",
                            "author": {"login": "dev"},
                            "mergeCommit": {"oid": "m5"},
                            "commits": [{"oid": "c5"}],
                            "files": [{"path": "src/app.py"}],
                            "closingIssuesReferences": [],
                            "createdAt": iso_at(0),
                            "mergedAt": iso_at(1),
                            "updatedAt": iso_at(1),
                        }
                    ]
                )
            )
        if "issue" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 6,
                            "title": "token=canaryToken",
                            "state": "OPEN",
                            "createdAt": iso_at(0),
                            "updatedAt": iso_at(1),
                        }
                    ]
                )
            )
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(3), as_of=iso_at(20))
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM git_commits WHERE instr(subject, 'canaryToken') > 0"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM gh_prs WHERE instr(title, 'canaryToken') > 0"
            ).fetchone()[0]
            == 0
        )
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM gh_issues WHERE instr(title, 'canaryToken') > 0"
            ).fetchone()[0]
            == 0
        )
        conn.execute(
            "INSERT INTO git_commits (repo_key, sha, ts, subject, changed_files_json) "
            "VALUES ('org/repo', 'rawsha', ?, 'fix: token=canaryToken', ?)",
            (iso_at(2), json.dumps(["src/app.py"])),
        )
        conn.commit()
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(3))
        assert "canaryToken" not in str(candidates)
        assert candidates
    finally:
        conn.close()


def test_failed_github_requests_preserve_events_and_cursor() -> None:
    events = [{"event": "reopened", "created_at": iso_at(4)}]
    state: dict[str, Any] = {"phase": 1}

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "issue" in argv and "list" in argv:
            if state["phase"] == 3:
                return _completed("", returncode=1, stderr="issue list failed")
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 12,
                            "title": "Bug",
                            "state": "OPEN",
                            "createdAt": iso_at(1),
                            "updatedAt": iso_at(4),
                        }
                    ]
                )
            )
        if "api" in argv:
            if state["phase"] == 2:
                return _completed("", returncode=1, stderr="events failed")
            return _completed(json.dumps(events))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(6), runner=fake)
        before = conn.execute(
            "SELECT reopened_events_json, rework_label_events_json FROM gh_issues WHERE number = 12"
        ).fetchone()
        cursor_before = conn.execute(
            "SELECT cursor FROM sources WHERE source = 'github'"
        ).fetchone()
        assert before is not None and json.loads(before[0])
        assert cursor_before is not None and cursor_before[0] == iso_at(6)

        state["phase"] = 2
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(8), runner=fake)
        after = conn.execute(
            "SELECT reopened_events_json, rework_label_events_json FROM gh_issues WHERE number = 12"
        ).fetchone()
        source = conn.execute(
            "SELECT status, cursor FROM sources WHERE source = 'github'"
        ).fetchone()
        assert after == before
        assert source is not None and source[0] != "ok" and source[1] == iso_at(6)

        state["phase"] = 3
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(9), runner=fake)
        after3 = conn.execute(
            "SELECT reopened_events_json, rework_label_events_json FROM gh_issues WHERE number = 12"
        ).fetchone()
        source3 = conn.execute(
            "SELECT status, cursor FROM sources WHERE source = 'github'"
        ).fetchone()
        assert after3 == before
        assert source3 is not None and source3[0] != "ok" and source3[1] == iso_at(6)
    finally:
        conn.close()


def test_rework_window_filtering_before_collapse() -> None:
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO gh_issues (repo_key, number, title, state, labels_json, created_at, "
            "updated_at, reopened_events_json, rework_label_events_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "org/repo",
                12,
                "Bug",
                "open",
                json.dumps([]),
                iso_at(0),
                iso_at(5),
                json.dumps(
                    [
                        {"event": "reopened", "created_at": iso_at(2)},
                        {"event": "reopened", "created_at": iso_at(4)},
                    ]
                ),
                json.dumps(
                    [
                        {
                            "event": "labeled",
                            "label": {"name": "needs-info"},
                            "created_at": iso_at(1),
                        },
                        {"event": "labeled", "label": {"name": "rework"}, "created_at": iso_at(4)},
                        {
                            "event": "unlabeled",
                            "label": {"name": "rework"},
                            "created_at": iso_at(5),
                        },
                    ]
                ),
            ),
        )
        conn.commit()
        late = git_gh.find_implicit_rework_candidates(conn, iso_at(3), iso_at(6))
        late_kinds = {(str(item["kind"]), str(item["ts"])) for item in late}
        assert ("reopened_issue", iso_at(4)) in late_kinds
        assert ("rework_label_episode", iso_at(4)) in late_kinds
        early = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(3))
        assert [(str(item["kind"]), str(item["ts"])) for item in early] == [
            ("reopened_issue", iso_at(2))
        ]
    finally:
        conn.close()


def test_item_updated_after_until_still_collects_events() -> None:
    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "issue" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 7,
                            "title": "Bug",
                            "state": "OPEN",
                            "createdAt": iso_at(0),
                            "updatedAt": iso_at(10),
                        }
                    ]
                )
            )
        if "api" in argv:
            return _completed(json.dumps([{"event": "reopened", "created_at": iso_at(4)}]))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(3), iso_at(6), runner=fake)
        row = conn.execute("SELECT reopened_events_json FROM gh_issues WHERE number = 7").fetchone()
        assert row is not None and json.loads(row[0])
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(3), iso_at(6))
        assert [(str(item["kind"]), str(item["ts"])) for item in candidates] == [
            ("reopened_issue", iso_at(4))
        ]
    finally:
        conn.close()


def test_pr_files_paged_beyond_100() -> None:
    files = [{"path": f"f{i}"} for i in range(100)]

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        joined = " ".join(argv)
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 5,
                            "title": "Feat",
                            "state": "MERGED",
                            "mergeCommit": {"oid": "m5"},
                            "commits": [{"oid": "c5"}],
                            "files": files,
                            "closingIssuesReferences": [],
                            "createdAt": iso_at(0),
                            "mergedAt": iso_at(1),
                            "updatedAt": iso_at(1),
                        }
                    ]
                )
            )
        if "/pulls/5/files" in joined:
            return _completed(json.dumps([{"filename": f"f{i}"} for i in range(101)]))
        if "api" in argv:
            return _completed("[]")
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        row = conn.execute("SELECT changed_files_json FROM gh_prs WHERE number = 5").fetchone()
        assert row is not None
        stored = json.loads(row[0])
        assert len(stored) == 101 and "f100" in stored
        conn.execute(
            "INSERT INTO git_commits (repo_key, sha, ts, subject, changed_files_json) "
            "VALUES ('org/repo', 'fixsha', ?, 'fix: followup', ?)",
            (iso_at(2), json.dumps(["f100"])),
        )
        conn.commit()
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(3))
        assert any(item["kind"] == "post_merge_fix_72h" for item in candidates)
    finally:
        conn.close()


def test_github_full_page_graphql_fallback_adds_oldest_item() -> None:
    primary = [
        {
            "number": number,
            "title": "Old",
            "state": "CLOSED",
            "files": [],
            "commits": [],
            "closingIssuesReferences": [],
            "createdAt": iso_at(-30),
            "updatedAt": iso_at(-30),
        }
        for number in range(1001, 1, -1)
    ]
    oldest = {
        "number": 1,
        "title": "Oldest",
        "state": "CLOSED",
        "createdAt": iso_at(-30),
        "updatedAt": iso_at(1),
    }

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "graphql" in argv:
            return _completed(
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequests": {
                                    "nodes": [oldest],
                                    "pageInfo": {"hasNextPage": False, "endCursor": "x"},
                                }
                            }
                        }
                    }
                )
            )
        if "pr" in argv and "list" in argv:
            return _completed(json.dumps(primary))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        row = conn.execute("SELECT number FROM gh_prs WHERE number = 1").fetchone()
        assert row is not None
    finally:
        conn.close()


def test_non_ascii_git_paths_excluded_and_overlap(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "unicode")
    _run_git(repo, "remote", "add", "origin", "https://github.com/org/repo.git")
    _write(repo / "src" / "é.py", "line\n")
    _write(repo / "é" / "uv.lock", "lock\n" * 51)
    _commit(repo, "fix: unicode", 2)
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(3), as_of=iso_at(20))
        row = conn.execute("SELECT changed_files_json, added_lines FROM git_commits").fetchone()
        assert row is not None
        assert json.loads(row[0]) == ["src/é.py"]
        assert row[1] == 1
        conn.execute(
            "INSERT INTO gh_prs (repo_key, number, merged_at, changed_files_json) "
            "VALUES (?, ?, ?, ?)",
            ("org/repo", 1, iso_at(1), json.dumps(["src/é.py"])),
        )
        conn.commit()
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(3))
        assert any(item["kind"] == "post_merge_fix_72h" for item in candidates)
        assert (
            git_gh.compute_keep_rate(repo, iso_at(0), iso_at(3), as_of=iso_at(20))[
                "mature_7d_added"
            ]
            == 1
        )
    finally:
        conn.close()


def test_git_rename_non_ascii_uses_new_path(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "renameunicode")
    _write(repo / "é.txt", "a\nb\nc\n")
    _commit(repo, "initial", 0)
    os.rename(repo / "é.txt", repo / "é2.txt")
    _commit(repo, "rename é", 1)
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(2), as_of=iso_at(20))
        row = conn.execute(
            "SELECT changed_files_json FROM git_commits WHERE subject = 'rename é'"
        ).fetchone()
        assert row is not None
        assert json.loads(row[0]) == ["é2.txt"]
    finally:
        conn.close()


def test_merge_only_deletion_counts_in_keep_rate(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "mergeevil")
    _write(repo / "f", "first\nsecond\n")
    _commit(repo, "cohort", 0)
    _run_git(repo, "branch", "other")
    _write(repo / "b", "b\n")
    _commit(repo, "main", 1)
    _run_git(repo, "checkout", "other")
    _write(repo / "c", "c\n")
    _commit(repo, "other", 1)
    _run_git(repo, "checkout", "main")
    _run_git(repo, "merge", "--no-ff", "--no-commit", "other", day=2)
    _write(repo / "f", "first\n")
    _commit(repo, "fix: remove second", 2)
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(3), as_of=iso_at(20))
        row = conn.execute(
            "SELECT changed_files_json, deleted_lines FROM git_commits WHERE subject LIKE 'fix%'"
        ).fetchone()
        assert row is not None
        assert json.loads(row[0]) == ["f"]
        assert row[1] == 1
        result = git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of=iso_at(20))
        assert result["keep_rate_7d_pct"] == pytest.approx(50.0)
        assert result["keep_rate_14d_pct"] == pytest.approx(50.0)
    finally:
        conn.close()


def test_backdated_intermediate_commit_keeps_ancestor(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "skew")
    _write(repo / "a", "line\n")
    _commit(repo, "cohort", 0)
    _write(repo / "b", "line\n")
    _commit(repo, "skewed", -5)
    _write(repo / "a", "")
    _commit(repo, "remove", 1)
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(1), as_of=iso_at(20))
        subjects = {row[0] for row in conn.execute("SELECT subject FROM git_commits").fetchall()}
        assert subjects == {"cohort", "remove"}
        result = git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of=iso_at(20))
        assert result["mature_7d_added"] == 1
        assert result["keep_rate_7d_pct"] == pytest.approx(0.0)
    finally:
        conn.close()


def test_keep_rate_requires_valid_as_of(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "young")
    _write(repo / "a", "line\n")
    _commit(repo, "start", 0)
    with pytest.raises(ValueError):
        git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of="bad")
    with pytest.raises(ValueError):
        git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1))
    conn = _db()
    try:
        with pytest.raises(ValueError):
            git_gh.compute_keep_rate_from_db(conn, iso_at(0), iso_at(1), as_of="bad")
        with pytest.raises(ValueError):
            git_gh.compute_keep_rate_from_db(conn, iso_at(0), iso_at(1))
    finally:
        conn.close()


def test_keep_rate_numstat_only_in_window_through_skewed_parent(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")

    def head_sha() -> str:
        return subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    _write(repo / "old.txt", "old\n")
    _commit(repo, "old history", -30)
    old_sha = head_sha()
    _write(repo / "f", "orig1\norig2\n")
    _commit(repo, "cohort", 0)
    day0_sha = head_sha()
    _write(repo / "other.txt", "other\n")
    _commit(repo, "skewed intervening", -5)
    skewed_sha = head_sha()
    _write(repo / "f", "orig1\n")
    _commit(repo, "delete one", 2)
    day2_sha = head_sha()
    known = {old_sha, day0_sha, skewed_sha, day2_sha}
    calls: list[list[str]] = []

    def recording(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return subprocess.run(argv, capture_output=True, text=True)

    result = git_gh.compute_keep_rate(
        repo, iso_at(0), iso_at(1), as_of=iso_at(16), runner=recording
    )
    assert result["mature_7d_added"] == 2
    assert result["keep_rate_7d_pct"] == pytest.approx(50.0)
    assert result["keep_rate_14d_pct"] == pytest.approx(50.0)
    log_calls = [argv for argv in calls if "log" in argv]
    assert any("--all" in argv and "--numstat" not in argv for argv in log_calls)
    numstat_calls = [argv for argv in log_calls if "--numstat" in argv]
    assert numstat_calls
    assert all("--all" not in argv for argv in numstat_calls)
    assert all(
        "--end-of-options" in argv
        and argv.index("--end-of-options")
        < min(argv.index(token) for token in argv if token in known)
        for argv in numstat_calls
    )
    requested = {token for argv in numstat_calls for token in argv if token in known}
    assert requested == {day0_sha, day2_sha}


def test_failed_numstat_returns_no_commits(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "failedstats")
    _write(repo / "f", "orig1\n")
    _commit(repo, "cohort", 0)
    shas = [f"{i:040x}" for i in range(257)]
    index = {sha: position for position, sha in enumerate(shas)}
    metadata = "".join(
        f"\x1e{sha}\x1f{shas[position - 1] if position else ''}"
        f"\x1f{1704067200 + position}\x1fsubject{position}\n"
        for position, sha in enumerate(shas)
    )
    for mode in ("nonzero", "missing"):
        batch_sizes: list[int] = []

        def fake(
            argv: list[str], mode: str = mode, batch_sizes: list[int] = batch_sizes
        ) -> subprocess.CompletedProcess[str]:
            if "--numstat" in argv:
                requested = argv[argv.index("--end-of-options") + 1 :]
                batch_sizes.append(len(requested))
                if len(batch_sizes) > 1:
                    if mode == "nonzero":
                        return _completed("", returncode=1, stderr="numstat failed")
                    return _completed("")
                return _completed(
                    "".join(
                        f"\x1e{sha}\x1f{shas[index[sha] - 1] if index[sha] else ''}"
                        f"\x1f{1704067200 + index[sha]}\x1fsubject\n1\t0\tf\n"
                        for sha in requested
                    )
                )
            if "log" in argv:
                return _completed(metadata)
            return subprocess.run(argv, capture_output=True, text=True)

        assert git_gh._fetch_git_commits(repo, fake, None, None) == []
        assert batch_sizes == [256, 1]
        batch_sizes.clear()
        conn = _db()
        try:
            git_gh.collect_git(conn, [repo], iso_at(0), iso_at(1), as_of=iso_at(16), runner=fake)
            assert conn.execute("SELECT COUNT(*) FROM git_commits").fetchone()[0] == 0
            assert batch_sizes == [256, 1]
        finally:
            conn.close()


def test_keep_rate_200_linear_commits_fast() -> None:
    log = "".join(
        f"\x1e{i}\x1f{i - 1}\x1f{1704067200 + i}\x1fsubject\n1\t1\tsrc/app.py\n" for i in range(200)
    )

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return _completed(log)

    start = time.monotonic()
    result = git_gh.compute_keep_rate(".", iso_at(0), iso_at(1), as_of=iso_at(16), runner=fake)
    elapsed = time.monotonic() - start
    assert result["mature_7d_added"] == 200
    assert elapsed < 0.3


def test_closing_issue_matcher_rejects_bare_and_cross_repo() -> None:
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO gh_prs (repo_key, number, merged_at, changed_files_json, "
            "closing_issues_json) "
            "VALUES ('org/repo', 2, ?, ?, '[7]')",
            (iso_at(0), json.dumps(["f"])),
        )
        subjects = [
            "feat: close 7 windows",
            "feat: other/repo#7",
            "feat: #7",
            "feat: org/repo#7",
            "feat: close 8 windows",
        ]
        for index, subject in enumerate(subjects):
            conn.execute(
                "INSERT INTO git_commits (repo_key, sha, ts, subject, changed_files_json) "
                "VALUES ('org/repo', ?, ?, ?, ?)",
                (str(index), iso_at(1), subject, json.dumps(["f"])),
            )
        conn.commit()
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(6))
        summaries = [str(item["summary"]) for item in candidates]
        assert any("#7" in summary and "close 7 windows" not in summary for summary in summaries)
        assert sum(1 for item in candidates if item["kind"] == "post_merge_fix_72h") == 2
        assert not any("close 7 windows" in summary for summary in summaries)
        assert not any("other/repo#7" in summary for summary in summaries)
    finally:
        conn.close()


def test_non_github_remote_never_invokes_gh() -> None:
    calls: list[list[str]] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return _completed("")

    conn = _db()
    try:
        git_gh.collect_github(
            conn,
            [
                "https://gitlab.example.invalid/team/private.git",
                "git@other.invalid:x/y.git",
            ],
            iso_at(0),
            iso_at(6),
            runner=fake,
        )
        assert calls == []
        assert conn.execute("SELECT COUNT(*) FROM gh_prs").fetchone()[0] == 0
    finally:
        conn.close()


def test_runner_called_with_single_argument(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "young")
    _write(repo / "a", "line\n")
    _commit(repo, "start", 0)

    def real_run(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(argv, capture_output=True, text=True)

    def fake(
        argv: list[str],
        helper: Callable[[list[str]], subprocess.CompletedProcess[str]] = real_run,
    ) -> subprocess.CompletedProcess[str]:
        return helper(argv)

    result = git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of=iso_at(20), runner=fake)
    assert result["mature_7d_added"] == 1


def test_find_candidates_200_prs_2000_commits_fast() -> None:
    conn = _db()
    try:
        conn.executemany(
            "INSERT INTO gh_prs (repo_key, number, merged_at, changed_files_json) "
            "VALUES ('org/repo', ?, ?, '[\"f\"]')",
            [(index, iso_at(-120)) for index in range(200)],
        )
        conn.executemany(
            "INSERT INTO git_commits (repo_key, sha, ts, subject, changed_files_json) "
            "VALUES ('org/repo', ?, ?, 'feat: x', '[\"f\"]')",
            [(str(index), iso_at(1)) for index in range(2000)],
        )
        conn.commit()
        start = time.monotonic()
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(10))
        elapsed = time.monotonic() - start
        assert candidates == []
        assert elapsed < 0.2
    finally:
        conn.close()


def test_overflow_graphql_uses_commit_oid_and_search_uses_lower_bound() -> None:
    primary = [
        {
            "number": number,
            "title": "Old",
            "state": "CLOSED",
            "files": [],
            "commits": [],
            "closingIssuesReferences": [],
            "mergeCommit": {"oid": f"m{number}"},
            "createdAt": iso_at(-30),
            "updatedAt": iso_at(-30),
        }
        for number in range(1001, 1, -1)
    ]
    oldest = {
        "number": 1,
        "title": "Oldest in window",
        "state": "CLOSED",
        "files": [],
        "commits": [],
        "closingIssuesReferences": [],
        "mergeCommit": {"oid": "m1"},
        "createdAt": iso_at(-30),
        "updatedAt": iso_at(1),
    }
    graphql_queries: list[str] = []
    search_argv: list[str] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        joined = " ".join(argv)
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "graphql" in argv:
            graphql_queries.append(joined)
            return _completed("", returncode=1, stderr="graphql unavailable")
        if "pr" in argv and "list" in argv and "--search" in argv:
            search_argv.append(joined)
            return _completed(json.dumps([oldest]))
        if "pr" in argv and "list" in argv:
            return _completed(json.dumps(primary))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        assert graphql_queries
        assert all(
            "commits(first: 100) { nodes { commit { oid } }" in query for query in graphql_queries
        )
        assert all(
            "commits(first: 100) { nodes { oid } }" not in query for query in graphql_queries
        )
        assert search_argv
        assert "updated:>=2024-01-01T00:00:00Z" in search_argv[0]
        assert conn.execute("SELECT number FROM gh_prs WHERE number = 1").fetchone() is not None
        source = conn.execute("SELECT status FROM sources WHERE source = 'github'").fetchone()
        assert source is not None and source[0] == "offline"
    finally:
        conn.close()


def test_rest_commit_cap_continues_via_graphql_pagination() -> None:
    graphql_argv: list[list[str]] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        joined = " ".join(argv)
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "graphql" in argv:
            graphql_argv.append(list(argv))
            if "cursor=c250" in joined:
                nodes = [{"commit": {"oid": "250"}}]
                has_next = False
                end_cursor = "c251"
            else:
                nodes = [{"commit": {"oid": str(i)}} for i in range(250)]
                has_next = True
                end_cursor = "c250"
            return _completed(
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "number": 5,
                                    "commits": {
                                        "nodes": nodes,
                                        "pageInfo": {
                                            "hasNextPage": has_next,
                                            "endCursor": end_cursor,
                                        },
                                    },
                                }
                            }
                        }
                    }
                )
            )
        if "pr" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 5,
                            "title": "Feat",
                            "state": "MERGED",
                            "mergeCommit": {"oid": "m5"},
                            "commits": [{"oid": str(i)} for i in range(100)],
                            "files": [{"path": "src/app.py"}],
                            "closingIssuesReferences": [],
                            "createdAt": iso_at(0),
                            "mergedAt": iso_at(1),
                            "updatedAt": iso_at(1),
                        }
                    ]
                )
            )
        if "/pulls/5/commits" in joined:
            return _completed(json.dumps([{"sha": str(i)} for i in range(250)]))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        assert graphql_argv
        assert all("nodes { commit { oid } }" in " ".join(argv) for argv in graphql_argv)
        row = conn.execute("SELECT commit_shas_json FROM gh_prs WHERE number = 5").fetchone()
        assert row is not None
        stored = json.loads(row[0])
        assert len(stored) == 251 and "250" in stored
        source = conn.execute("SELECT status FROM sources WHERE source = 'github'").fetchone()
        assert source is not None and source[0] == "ok"
    finally:
        conn.close()


def test_graphql_pr_values_cursor_pagination_uses_raw_cursor_flags() -> None:
    pr_argv: list[list[str]] = []

    def fake_pr(argv: list[str]) -> subprocess.CompletedProcess[str]:
        pr_argv.append(list(argv))
        joined = " ".join(argv)
        if "cursor=MTAw" in joined:
            nodes = [{"path": "src/b.py"}]
            has_next = False
            end_cursor = "MjAw"
        else:
            nodes = [{"path": "src/a.py"}]
            has_next = True
            end_cursor = "MTAw"
        return _completed(
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "number": 5,
                                "files": {
                                    "nodes": nodes,
                                    "pageInfo": {
                                        "hasNextPage": has_next,
                                        "endCursor": end_cursor,
                                    },
                                },
                            }
                        }
                    }
                }
            )
        )

    values, complete, error = git_gh._fetch_graphql_pr_values(fake_pr, "org/repo", 5, "files")
    assert values == ["src/a.py", "src/b.py"]
    assert complete
    assert error == ""
    assert len(pr_argv) == 2
    for argv in pr_argv:
        joined = " ".join(argv)
        assert "pullRequest(number:$num)" in joined
        assert "pullRequests(" not in joined
        assert "$endCursor" not in joined
        assert "endCursor=" not in joined
        assert "limit=1" not in argv
    assert any(
        pr_argv[1][index : index + 2] == ["-f", "cursor=MTAw"]
        for index in range(len(pr_argv[1]) - 1)
    )
    assert not any(
        pr_argv[1][index : index + 2] == ["-F", "cursor=MTAw"]
        for index in range(len(pr_argv[1]) - 1)
    )

    items_argv: list[list[str]] = []

    def fake_items(argv: list[str]) -> subprocess.CompletedProcess[str]:
        items_argv.append(list(argv))
        joined = " ".join(argv)
        if "endCursor=Y3Vyc29y" in joined:
            nodes = [{"number": 2}]
            has_next = False
            end_cursor = "eA=="
        else:
            nodes = [{"number": 1}]
            has_next = True
            end_cursor = "Y3Vyc29y"
        return _completed(
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "nodes": nodes,
                                "pageInfo": {
                                    "hasNextPage": has_next,
                                    "endCursor": end_cursor,
                                },
                                "totalCount": 2,
                            }
                        }
                    }
                }
            )
        )

    items, items_complete, items_error = git_gh._graphql_items(
        fake_items, "org/repo", "pullRequests"
    )
    assert [item.get("number") for item in items] == [1, 2]
    assert items_complete
    assert items_error == ""
    assert len(items_argv) == 2
    assert any(
        items_argv[1][index : index + 2] == ["-f", "endCursor=Y3Vyc29y"]
        for index in range(len(items_argv[1]) - 1)
    )
    assert not any(
        items_argv[1][index : index + 2] == ["-F", "endCursor=Y3Vyc29y"]
        for index in range(len(items_argv[1]) - 1)
    )


def test_graphql_overflow_paginates_past_100_pages() -> None:
    pages: list[int] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "graphql" in argv:
            count = len(pages) * 100
            pages.append(count)
            if count == 10000:
                nodes = [{"number": 1, "createdAt": iso_at(0), "updatedAt": iso_at(1)}]
            else:
                nodes = [
                    {"number": i, "createdAt": iso_at(10), "updatedAt": iso_at(10)}
                    for i in range(10001 - count, 9901 - count, -1)
                ]
            return _completed(
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "issues": {
                                    "nodes": nodes,
                                    "totalCount": 10001,
                                    "pageInfo": {
                                        "hasNextPage": count < 10000,
                                        "endCursor": str(count + 100),
                                    },
                                }
                            }
                        }
                    }
                )
            )
        if "issue" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {"number": i, "createdAt": iso_at(10), "updatedAt": iso_at(10)}
                        for i in range(10001, 9001, -1)
                    ]
                )
            )
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        assert len(pages) == 101
        rows = conn.execute("SELECT number FROM gh_issues").fetchall()
        assert rows == [(1,)]
        source = conn.execute("SELECT status FROM sources WHERE source = 'github'").fetchone()
        assert source is not None and source[0] == "ok"
    finally:
        conn.close()


def test_failed_nested_pagination_preserves_stored_pr_and_cursor() -> None:
    state = {"phase": 1}
    closing_ref = {
        "number": 7,
        "repository": {"name": "other", "owner": {"login": "org"}},
        "url": "https://github.com/org/other/issues/7",
    }

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        joined = " ".join(argv)
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "graphql" in argv:
            if state["phase"] == 2:
                return _completed("", returncode=1, stderr="graphql failed")
            return _completed(
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "number": 3,
                                    "commits": {
                                        "nodes": [{"commit": {"oid": str(i)}} for i in range(250)],
                                        "pageInfo": {"hasNextPage": False, "endCursor": "x"},
                                    },
                                }
                            }
                        }
                    }
                )
            )
        if "pr" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 3,
                            "title": "Feat",
                            "state": "MERGED",
                            "mergeCommit": {"oid": "m3"},
                            "commits": [{"oid": str(i)} for i in range(100)],
                            "files": [{"path": str(i)} for i in range(100)],
                            "closingIssuesReferences": [closing_ref],
                            "createdAt": iso_at(0),
                            "mergedAt": iso_at(1),
                            "updatedAt": iso_at(1),
                        }
                    ]
                )
            )
        if "/pulls/3/files" in joined or "/pulls/3/commits" in joined:
            if state["phase"] == 2:
                return _completed("", returncode=1, stderr="rest failed")
            if "/files" in joined:
                return _completed(json.dumps([{"filename": str(i)} for i in range(101)]))
            return _completed(json.dumps([{"sha": str(i)} for i in range(250)]))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        row = conn.execute(
            "SELECT json_array_length(changed_files_json), "
            "json_array_length(commit_shas_json), closing_issues_json FROM gh_prs"
        ).fetchone()
        source = conn.execute(
            "SELECT status, cursor, last_synced_at FROM sources WHERE source = 'github'"
        ).fetchone()
        assert row == (101, 250, '["org/other#7"]')
        assert source == ("ok", iso_at(3), iso_at(3))
        state["phase"] = 2
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(4), runner=fake)
        row_after = conn.execute(
            "SELECT json_array_length(changed_files_json), "
            "json_array_length(commit_shas_json), closing_issues_json FROM gh_prs"
        ).fetchone()
        source_after = conn.execute(
            "SELECT status, cursor, last_synced_at FROM sources WHERE source = 'github'"
        ).fetchone()
        assert row_after == row
        assert source_after == ("offline", iso_at(3), iso_at(3))
    finally:
        conn.close()


def test_clean_merge_branch_deletions_not_counted_twice(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "cleanmerge")
    lines = [f"{i}\n" for i in range(10)]
    _write(repo / "f", "".join(lines))
    _commit(repo, "cohort", 0)
    _run_git(repo, "branch", "other")
    _write(repo / "f", "".join(lines[1:]))
    _commit(repo, "main", 1)
    _run_git(repo, "checkout", "other")
    _write(repo / "f", "".join(lines[:-1]))
    _commit(repo, "other", 1)
    _run_git(repo, "checkout", "main")
    _run_git(repo, "merge", "--no-ff", "--no-edit", "other", day=2)
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(3), as_of=iso_at(20))
        merge_row = conn.execute(
            "SELECT deleted_lines FROM git_commits WHERE subject LIKE 'Merge%'"
        ).fetchone()
        assert merge_row is not None and merge_row[0] == 0
        result = git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of=iso_at(20))
        assert result["keep_rate_7d_pct"] == pytest.approx(80.0)
    finally:
        conn.close()


def test_non_utf8_historical_filename_keeps_cohort(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "nonutf8")
    old_ts = int((BASE + timedelta(days=-50)).timestamp())
    cohort_ts = int(BASE.timestamp())
    stream = (
        b"commit refs/heads/main\n"
        + f"committer Test <test@example.invalid> {old_ts} +0000\n".encode()
        + b"data 3\nold\n"
        + b"M 100644 inline old-\xff\n"
        + b"data 2\na\n\n"
        + b"commit refs/heads/main\n"
        + f"committer Test <test@example.invalid> {cohort_ts} +0000\n".encode()
        + b"data 6\ncohort\n"
        + b"M 100644 inline valid\n"
        + b"data 4\nabc\n\n"
    )
    subprocess.run(
        ["git", "-C", str(repo), "fast-import", "--quiet"],
        input=stream,
        check=True,
        capture_output=True,
    )
    conn = _db()
    try:
        git_gh.collect_git(conn, [repo], iso_at(0), iso_at(3), as_of=iso_at(20))
        assert conn.execute("SELECT COUNT(*) FROM git_commits").fetchone()[0] == 1
        result = git_gh.compute_keep_rate(repo, iso_at(0), iso_at(1), as_of=iso_at(20))
        assert result["mature_7d_added"] == 1
        assert result["keep_rate_7d_pct"] == pytest.approx(100.0)
    finally:
        conn.close()


def test_out_of_window_merges_spawn_no_extra_git_processes() -> None:
    calls: list[list[str]] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if "log" in argv:
            return _completed(
                "".join(
                    f"\x1e{i}\x1f{i - 1} {i - 2}\x1f{1604067200 + i}\x1fmerge\n" for i in range(500)
                )
            )
        return _completed("")

    result = git_gh.compute_keep_rate(".", iso_at(0), iso_at(1), as_of=iso_at(16), runner=fake)
    assert result["mature_7d_added"] == 0
    assert len(calls) <= 2


def test_username_less_scp_non_github_remote_never_invokes_gh() -> None:
    calls: list[list[str]] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        return _completed("")

    conn = _db()
    try:
        git_gh.collect_github(
            conn,
            ["gitlab.example.invalid:team/private.git"],
            iso_at(0),
            iso_at(3),
            runner=fake,
        )
        assert calls == []
        assert conn.execute("SELECT COUNT(*) FROM gh_prs").fetchone()[0] == 0
    finally:
        conn.close()


def test_cross_repo_closing_issue_matches_only_qualified_reference() -> None:
    closing_ref = {
        "number": 7,
        "repository": {"name": "other", "owner": {"login": "org"}},
        "url": "https://github.com/org/other/issues/7",
    }

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 3,
                            "title": "Feat",
                            "state": "MERGED",
                            "mergeCommit": {"oid": "m3"},
                            "commits": [{"oid": "c3"}],
                            "files": [{"path": "f"}],
                            "closingIssuesReferences": [closing_ref],
                            "createdAt": iso_at(0),
                            "mergedAt": iso_at(1),
                            "updatedAt": iso_at(1),
                        }
                    ]
                )
            )
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(3), runner=fake)
        stored = conn.execute("SELECT closing_issues_json FROM gh_prs WHERE number = 3").fetchone()
        assert stored is not None and json.loads(stored[0]) == ["org/other#7"]
        for sha, subject in (("a", "feat: #7"), ("b", "feat: org/other#7")):
            conn.execute(
                "INSERT INTO git_commits (repo_key, sha, ts, subject, changed_files_json) "
                "VALUES ('org/repo', ?, ?, ?, ?)",
                (sha, iso_at(2), subject, json.dumps(["f"])),
            )
        conn.commit()
        candidates = git_gh.find_implicit_rework_candidates(conn, iso_at(0), iso_at(6))
        summaries = [str(item["summary"]) for item in candidates]
        assert any("feat: org/other#7" in summary for summary in summaries)
        assert not any(
            "feat: #7" in summary and "org/other#7" not in summary for summary in summaries
        )
    finally:
        conn.close()


def test_rework_episode_not_duplicated_across_window_boundary() -> None:
    conn = _db()
    try:
        conn.execute(
            "INSERT INTO gh_issues (repo_key, number, rework_label_events_json) VALUES (?, ?, ?)",
            (
                "org/repo",
                1,
                json.dumps(
                    [
                        {"event": "labeled", "label": "rework", "created_at": iso_at(1)},
                        {"event": "unlabeled", "label": "rework", "created_at": iso_at(3)},
                    ]
                ),
            ),
        )
        conn.commit()

        def episode_ts(start_day: int, end_day: int) -> list[str]:
            return [
                str(item["ts"])
                for item in git_gh.find_implicit_rework_candidates(
                    conn, iso_at(start_day), iso_at(end_day)
                )
                if item["kind"] == "rework_label_episode"
            ]

        assert episode_ts(0, 2) == [iso_at(1)]
        assert episode_ts(2, 5) == []
        assert episode_ts(0, 5) == [iso_at(1)]
    finally:
        conn.close()


def test_collect_github_pr_list_omits_commits_and_enriches_in_window_only() -> None:
    pr_list_argv: list[list[str]] = []
    pr_view_argv: list[list[str]] = []
    in_window = {
        "number": 10,
        "title": "Add app",
        "state": "MERGED",
        "author": {"login": "dev"},
        "headRefName": "feat/app",
        "baseRefName": "main",
        "mergeCommit": {"oid": "merge10"},
        "files": [{"path": "src/app.py"}],
        "closingIssuesReferences": [{"number": 5}],
        "labels": [],
        "reviews": [],
        "createdAt": iso_at(1),
        "mergedAt": iso_at(2),
        "closedAt": iso_at(2),
        "updatedAt": iso_at(2),
        "url": "https://example.invalid/pr/10",
    }
    out_window = {
        **in_window,
        "number": 11,
        "mergeCommit": None,
        "createdAt": iso_at(-10),
        "mergedAt": None,
        "closedAt": iso_at(-9),
        "updatedAt": iso_at(-9),
        "url": "https://example.invalid/pr/11",
    }

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "view" in argv:
            pr_view_argv.append(list(argv))
            return _completed(json.dumps({"commits": [{"oid": "c10"}]}))
        if "pr" in argv and "list" in argv:
            pr_list_argv.append(list(argv))
            return _completed(json.dumps([in_window, out_window]))
        if "issue" in argv and "list" in argv:
            return _completed("[]")
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(10), runner=fake)
        assert pr_list_argv
        list_json = pr_list_argv[0][pr_list_argv[0].index("--json") + 1]
        assert "commits" not in list_json.split(",")
        assert len(pr_view_argv) == 1
        assert pr_view_argv[0][3] == "10"
        view_json = pr_view_argv[0][pr_view_argv[0].index("--json") + 1]
        assert "commits" in view_json.split(",")
        row = conn.execute("SELECT commit_shas_json FROM gh_prs WHERE number = 10").fetchone()
        assert row is not None
        assert json.loads(row[0]) == ["c10"]
    finally:
        conn.close()


def test_collect_github_pr_list_failure_still_fetches_issues() -> None:
    seen: list[list[str]] = []
    issues = [
        {
            "number": 12,
            "title": "Bug",
            "state": "OPEN",
            "author": {"login": "dev"},
            "labels": [{"name": "bug"}],
            "createdAt": iso_at(1),
            "updatedAt": iso_at(2),
            "closedAt": None,
            "url": "https://example.invalid/issues/12",
        }
    ]

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "list" in argv:
            return _completed("", returncode=1, stderr="pr list unavailable")
        if "issue" in argv and "list" in argv:
            return _completed(json.dumps(issues))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(10), runner=fake)
        assert any("issue" in argv and "list" in argv for argv in seen)
        row = conn.execute("SELECT number FROM gh_issues WHERE number = 12").fetchone()
        assert row is not None
    finally:
        conn.close()


def test_graphql_pull_requests_uses_limit_50_and_closing_first_20() -> None:
    seen: list[list[str]] = []

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        seen.append(list(argv))
        return _completed(
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "pullRequests": {
                                "nodes": [],
                                "pageInfo": {"hasNextPage": False, "endCursor": ""},
                            }
                        }
                    }
                }
            )
        )

    items, complete, error = git_gh._graphql_items(fake, "org/repo", "pullRequests")
    assert complete
    assert error == ""
    assert items == []
    assert seen
    assert "limit=50" in seen[0]
    assert "closingIssuesReferences(first: 20)" in " ".join(seen[0])


def test_enrich_pr_view_exception_or_invalid_json_preserves_cached_commits() -> None:
    pr = {
        "number": 15,
        "title": "Keep commits",
        "state": "MERGED",
        "author": {"login": "dev"},
        "headRefName": "feat/x",
        "baseRefName": "main",
        "mergeCommit": {"oid": "m15"},
        "files": [{"path": "a.py"}],
        "closingIssuesReferences": [],
        "labels": [],
        "reviews": [],
        "createdAt": iso_at(1),
        "mergedAt": iso_at(2),
        "closedAt": iso_at(2),
        "updatedAt": iso_at(2),
        "url": "https://example.invalid/pr/15",
    }
    mode = {"view": "ok"}

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "view" in argv:
            if mode["view"] == "ok":
                return _completed(json.dumps({"commits": [{"oid": "abc"}]}))
            if mode["view"] == "raise":
                raise OSError("network drop")
            return _completed("not-json")
        if "pr" in argv and "list" in argv:
            return _completed(json.dumps([pr]))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(5), runner=fake)
        assert conn.execute("SELECT commit_shas_json FROM gh_prs WHERE number = 15").fetchone() == (
            '["abc"]',
        )
        mode["view"] = "raise"
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(6), runner=fake)
        assert conn.execute("SELECT commit_shas_json FROM gh_prs WHERE number = 15").fetchone() == (
            '["abc"]',
        )
        src = conn.execute("SELECT status, cursor FROM sources WHERE source = 'github'").fetchone()
        assert src is not None and src[0] == "offline"
        assert src[1] == iso_at(5)
        mode["view"] = "bad-json"
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(7), runner=fake)
        assert conn.execute("SELECT commit_shas_json FROM gh_prs WHERE number = 15").fetchone() == (
            '["abc"]',
        )
        src2 = conn.execute("SELECT status, cursor FROM sources WHERE source = 'github'").fetchone()
        assert src2 is not None and src2[0] == "offline"
        assert src2[1] == iso_at(5)
    finally:
        conn.close()


def test_open_pr_with_commits_skips_pr_view() -> None:
    views: list[list[str]] = []
    open_pr = {
        "number": 21,
        "title": "WIP",
        "state": "OPEN",
        "author": {"login": "dev"},
        "headRefName": "feat/wip",
        "baseRefName": "main",
        "mergeCommit": None,
        "commits": [{"oid": "abc"}],
        "files": [{"path": "b.py"}],
        "closingIssuesReferences": [],
        "labels": [],
        "reviews": [],
        "createdAt": iso_at(1),
        "mergedAt": None,
        "closedAt": None,
        "updatedAt": iso_at(2),
        "url": "https://example.invalid/pr/21",
    }

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "view" in argv:
            views.append(list(argv))
            return _completed("", returncode=1, stderr="should not be called")
        if "pr" in argv and "list" in argv:
            return _completed(json.dumps([open_pr]))
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(5), runner=fake)
        assert views == []
        assert conn.execute("SELECT commit_shas_json FROM gh_prs WHERE number = 21").fetchone() == (
            '["abc"]',
        )
        src = conn.execute("SELECT status FROM sources WHERE source = 'github'").fetchone()
        assert src == ("ok",)
    finally:
        conn.close()


def test_collect_github_cache_skips_unchanged_pr_and_issue_and_refetches_on_update() -> None:
    calls: list[list[str]] = []
    pr_updated = {"ts": iso_at(2)}
    issue_updated = {"ts": iso_at(2)}

    def fake(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(list(argv))
        if argv[:2] == ["gh", "auth"]:
            return _completed("")
        if "pr" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 30,
                            "title": "Cached PR",
                            "state": "MERGED",
                            "author": {"login": "dev"},
                            "headRefName": "feat/c",
                            "baseRefName": "main",
                            "mergeCommit": {"oid": "m30"},
                            "files": [{"path": "c.py"}],
                            "closingIssuesReferences": [],
                            "labels": [],
                            "reviews": [],
                            "createdAt": iso_at(1),
                            "mergedAt": iso_at(2),
                            "closedAt": iso_at(2),
                            "updatedAt": pr_updated["ts"],
                            "url": "https://example.invalid/pr/30",
                        }
                    ]
                )
            )
        if "pr" in argv and "view" in argv:
            return _completed(json.dumps({"commits": [{"oid": "c30"}]}))
        if "issue" in argv and "list" in argv:
            return _completed(
                json.dumps(
                    [
                        {
                            "number": 40,
                            "title": "Cached Issue",
                            "state": "OPEN",
                            "author": {"login": "dev"},
                            "labels": [],
                            "createdAt": iso_at(1),
                            "updatedAt": issue_updated["ts"],
                            "closedAt": None,
                            "url": "https://example.invalid/issues/40",
                        }
                    ]
                )
            )
        return _completed("[]")

    conn = _db()
    try:
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(5), runner=fake, use_cache=True)
        first_views = [a for a in calls if "view" in a or "/events" in " ".join(a)]
        assert len(first_views) == 3

        calls.clear()
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(5), runner=fake, use_cache=True)
        second_views = [a for a in calls if "view" in a or "/events" in " ".join(a)]
        assert second_views == []

        calls.clear()
        pr_updated["ts"] = iso_at(3)
        git_gh.collect_github(conn, ["org/repo"], iso_at(0), iso_at(5), runner=fake, use_cache=True)
        third_views = [a for a in calls if "view" in a or "/events" in " ".join(a)]
        assert len(third_views) == 2
    finally:
        conn.close()
