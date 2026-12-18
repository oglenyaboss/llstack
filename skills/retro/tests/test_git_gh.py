from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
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
