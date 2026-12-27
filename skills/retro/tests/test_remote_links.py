from __future__ import annotations

import io
import itertools
import json
import subprocess
from pathlib import Path
from typing import Any

from retrolib import metrics, sync
from retrolib.store import RetroStore

SINCE = "2026-12-11T00:00:00+05:00"
UNTIL = "2026-12-19T00:00:00+05:00"
AS_OF = "2026-12-27T00:00:00+05:00"
HOST = "remote-host"
IN = "2026-12-12T10:00:00+05:00"
DAY_START = "2026-12-12T09:00:00+05:00"
DAY_END = "2026-12-12T18:00:00+05:00"
LATE_START = "2026-12-17T09:00:00+05:00"
LATE_END = "2026-12-17T20:00:00+05:00"
_SEQ = itertools.count()


def _repo(tmp_path: Path, dirname: str, origin: str | None = None) -> Path:
    path = tmp_path / f"run{next(_SEQ)}" / dirname
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(path),
            "remote",
            "add",
            "origin",
            origin or "git@github.com:org/repo.git",
        ],
        check=True,
    )
    return path


def _ask(path: Path, **kw: Any) -> dict[str, Any]:
    event_id = kw.pop("event_id", "remote-ask")
    repo_key = kw.pop("repo_key", "wt-7")
    lead = kw.pop("lead_session", "L")
    raw_repo_key = repo_key
    if kw.pop("omit_raw_repo", False):
        raw_repo_key = None
    return {
        "host": HOST,
        "event_id": event_id,
        "event": "ask",
        "ts": kw.pop("ts", IN),
        "lead_session": lead,
        "repo_key": repo_key,
        "repo_root": str(path),
        "branch": kw.pop("branch", "feature"),
        "name": "w1",
        "role": "worker",
        "harness": "pi",
        "final_outcome": "ok",
        "raw": {
            "event_id": event_id,
            **({"repo_key": raw_repo_key} if raw_repo_key is not None else {}),
            "repo_root": str(path),
            "project": str(path),
        },
    }


def _lead(path: Path, **kw: Any) -> dict[str, Any]:
    repo_key = kw.pop("repo_key", "wt-7")
    raw: dict[str, Any] = {"cwd": str(path), "project": str(path)}
    if not kw.pop("omit_raw_repo", False):
        raw = {"repo_key": repo_key, **raw}
    return {
        "host": HOST,
        "harness": "pi",
        "session_id": kw.pop("session_id", "L"),
        "role": "lead",
        "repo_key": repo_key,
        "project": str(path),
        "cwd": str(path),
        "started_at": kw.pop("started_at", DAY_START),
        "ended_at": kw.pop("ended_at", DAY_END),
        "raw": raw,
    }


def _turn(**kw: Any) -> dict[str, Any]:
    return {
        "host": HOST,
        "harness": "pi",
        "session_id": kw.pop("session_id", "L"),
        "turn_id": kw.pop("turn_id", "t1"),
        "ts": kw.pop("ts", IN),
        "role": "user",
        "repo_key": kw.pop("repo_key", "other/repo"),
        "excerpt": kw.pop("excerpt", "child-text"),
        "raw": {"repo_key": kw.pop("raw_repo_key", "other/repo")},
    }


def _usage(**kw: Any) -> dict[str, Any]:
    return {
        "host": HOST,
        "session_id": kw.pop("session_id", "L"),
        "entry_id": kw.pop("entry_id", "e1"),
        "source": "pi_session",
        "harness": "pi",
        "role": "lead",
        "repo_key": kw.pop("repo_key", "other/repo"),
        "ts": kw.pop("ts", IN),
        "model": "m1",
        "raw": {"repo_key": kw.pop("raw_repo_key", "other/repo")},
    }


def _commit(**kw: Any) -> dict[str, Any]:
    return {
        "repo_key": kw.pop("repo_key", "org/repo"),
        "sha": kw.pop("sha", "abc"),
        "ts": kw.pop("ts", "2026-12-11T04:00:00+05:00"),
        "subject": kw.pop("subject", "fix: handle null"),
        "changed_files": kw.pop("changed_files", ["src/app.py"]),
    }


def _pr(repo_key: str = "org/repo", number: int = 1, **kw: Any) -> dict[str, Any]:
    merged = kw.pop("merged_at", DAY_END.replace("18:00", "20:00"))
    return {
        "repo_key": repo_key,
        "number": number,
        "title": "Feature",
        "state": "merged",
        "merge_commit_sha": f"merge-{number}",
        "changed_files": ["src/app.py"],
        "closing_issues": [],
        "head_ref": kw.pop("head_ref", "feature"),
        "created_at": kw.pop("created_at", DAY_START),
        "merged_at": merged,
        "closed_at": merged,
    }


def _run(
    tmp_path: Path,
    *,
    asks: tuple[dict[str, Any], ...] = ({},),
    leads: tuple[dict[str, Any], ...] = ({},),
    turns: tuple[dict[str, Any], ...] = (),
    usages: tuple[dict[str, Any], ...] = (),
    commits: tuple[dict[str, Any], ...] = (),
    prs: tuple[dict[str, Any], ...] | None = None,
    exclude: list[str] | None = None,
    include: list[str] | None = None,
    import_exclude: list[str] | None = None,
    import_twice: bool = False,
    trap_checkout: bool = False,
    dirname: str = "wt-7",
    origin: str | None = None,
    snapshot: dict[str, Any] | None = None,
) -> tuple[dict[str, dict[str, Any]], str]:
    path = _repo(tmp_path, dirname, origin=origin)
    source = RetroStore(path.parent / "source.db")
    try:
        source.upsert_hd_events([_ask(path, **spec) for spec in asks])
        source.upsert_lead_sessions([_lead(path, **spec) for spec in leads])
        source.upsert_lead_turns([_turn(**spec) for spec in turns])
        source.upsert_usage_entries([_usage(**spec) for spec in usages])
        cfg = sync.load_config(
            None,
            {
                "host": HOST,
                "exclude_repos": exclude or [],
                "include_repos": include or [],
                "db_path": ":memory:",
            },
        )
        stream = io.StringIO()
        sync.export_bundle(cfg, SINCE, HOST, store=source, stream=stream)
        bundle = stream.getvalue()
    finally:
        source.close()

    dest = RetroStore(path.parent / "dest.db")
    try:
        if trap_checkout:
            dest.upsert_repo_checkouts([{"repo_key": "other/repo", "repo_path": str(path)}])
        dest.upsert_gh_prs(list(prs) if prs is not None else [_pr()])
        dest.upsert_git_commits([_commit(**spec) for spec in commits])

        def runner(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            del timeout
            return subprocess.CompletedProcess(cmd, 0, stdout=bundle, stderr="")

        result = sync.sync_remote(
            dest,
            {"name": HOST, "ssh": "peer@example.invalid", "collector_cmd": "collector.py"},
            SINCE,
            config=sync.load_config(None, {"exclude_repos": import_exclude or []}),
            runner=runner,
        )
        assert result["status"] == "ok", result
        if import_twice:
            result = sync.sync_remote(
                dest,
                {"name": HOST, "ssh": "peer@example.invalid", "collector_cmd": "collector.py"},
                SINCE,
                config=sync.load_config(None, {"exclude_repos": import_exclude or []}),
                runner=runner,
            )
            assert result["status"] == "ok", result
        if snapshot is not None:
            snapshot["turns"] = dest.conn.execute(
                "SELECT repo_key, excerpt FROM lead_turns ORDER BY turn_id"
            ).fetchall()
            snapshot["usages"] = dest.conn.execute(
                "SELECT repo_key, session_id FROM usage_entries ORDER BY entry_id"
            ).fetchall()
            snapshot["sessions"] = dest.conn.execute(
                "SELECT repo_key, session_id FROM lead_sessions ORDER BY session_id"
            ).fetchall()
            snapshot["events"] = dest.conn.execute(
                "SELECT repo_key, event_id FROM hd_events ORDER BY event_id"
            ).fetchall()
        report = metrics.compute_report(dest, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(dest, report, SINCE, UNTIL)
        return {str(t.get("pr_id")): t for t in packet["tasks"]}, bundle
    finally:
        dest.close()


def _event_ids(bundle: str) -> list[str]:
    return [
        str(r.get("event_id"))
        for r in (json.loads(line) for line in bundle.splitlines() if line.strip())
        if r.get("record_type") == "hd_events"
    ]


def test_r1_remote_origin_canonical_key_links_only_matching_repo(tmp_path: Path) -> None:
    tasks, bundle = _run(tmp_path, prs=(_pr(), _pr("other/repo")), trap_checkout=True)

    assert "git@github.com" not in bundle
    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]
    assert tasks["org/repo#1"]["lead_session_ids"] == ["L"]
    assert tasks["other/repo#1"]["hd_event_ids"] == ["unknown"]
    assert tasks["other/repo#1"]["lead_session_ids"] == ["unknown"]


def test_r1_exclude_canonical_repo_on_source_host(tmp_path: Path) -> None:
    _, bundle = _run(tmp_path, exclude=["org/repo"])

    assert "remote-ask" not in _event_ids(bundle)


def test_historical_qualified_repo_key_is_preserved(tmp_path: Path) -> None:
    spec = {"repo_key": "old/team"}
    tasks, bundle = _run(
        tmp_path,
        asks=(spec,),
        leads=(spec,),
        prs=(_pr("old/team"), _pr("org/repo")),
    )

    record = next(
        json.loads(line)
        for line in bundle.splitlines()
        if json.loads(line).get("event_id") == "remote-ask"
    )
    assert record["repo_key"] == "old/team"
    assert record["raw"]["repo_key"] == "old/team"
    assert tasks["old/team#1"]["hd_event_ids"] == ["remote-ask"]
    assert tasks["org/repo#1"]["hd_event_ids"] == ["unknown"]


def test_historical_exclude_old_team_suppresses(tmp_path: Path) -> None:
    spec = {"repo_key": "old/team"}
    _, bundle = _run(tmp_path, asks=(spec,), leads=(spec,), exclude=["old/team"])

    assert "remote-ask" not in _event_ids(bundle)


def test_historical_bare_alias_exclusion_is_preserved(tmp_path: Path) -> None:
    _, bundle = _run(tmp_path, exclude=["wt-7"], dirname="checkout")
    assert "remote-ask" not in _event_ids(bundle)

    tasks, _ = _run(tmp_path, dirname="checkout")
    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]


def test_r2_stale_same_branch_ask_and_lead_not_linked(tmp_path: Path) -> None:
    tasks, _ = _run(tmp_path, prs=(_pr(created_at=LATE_START, merged_at=LATE_END),))

    assert tasks["org/repo#1"]["hd_event_ids"] == ["unknown"]
    assert tasks["org/repo#1"]["hd_event_count"] == 0
    assert tasks["org/repo#1"]["lead_session_ids"] == ["unknown"]


def test_no_head_stale_lead_not_linked(tmp_path: Path) -> None:
    tasks, _ = _run(
        tmp_path,
        asks=(),
        prs=(_pr(head_ref="", created_at=LATE_START, merged_at=LATE_END),),
    )

    assert tasks["org/repo#1"]["hd_event_ids"] == ["unknown"]
    assert tasks["org/repo#1"]["lead_session_ids"] == ["unknown"]


def test_r3_known_branch_mismatch_rejects_ask_and_unrelated_lead(tmp_path: Path) -> None:
    tasks, _ = _run(
        tmp_path,
        asks=({"branch": "wrong", "lead_session": "L-wrong"},),
        leads=({"session_id": "unrelated-lead"},),
    )

    assert tasks["org/repo#1"]["hd_event_ids"] == ["unknown"]
    assert tasks["org/repo#1"]["lead_session_ids"] == ["unknown"]


def test_r3_exact_branch_wins_over_other_branch(tmp_path: Path) -> None:
    tasks, _ = _run(
        tmp_path,
        asks=(
            {"event_id": "other-ask", "ts": "2026-12-12T09:30:00+05:00", "branch": "wrong"},
            {},
        ),
    )

    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]
    assert tasks["org/repo#1"]["lead_session_ids"] == ["L"]


def test_review_child_explicit_other_repo_preserved_and_excluded(tmp_path: Path) -> None:
    common: dict[str, Any] = {"turns": ({},), "usages": ({},)}
    snap: dict[str, Any] = {}
    tasks, _ = _run(tmp_path, snapshot=snap, **common)
    assert snap["turns"] == [("other/repo", "child-text")]
    assert snap["usages"] == [("other/repo", "L")]
    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]

    excluded_snap: dict[str, Any] = {}
    tasks, _ = _run(
        tmp_path,
        exclude=["other/repo"],
        import_exclude=["other/repo"],
        snapshot=excluded_snap,
        **common,
    )
    assert excluded_snap["turns"] == []
    assert excluded_snap["usages"] == []
    assert excluded_snap["events"] == [("org/repo", "remote-ask")]


def test_review_alias_include_and_import_exclude_preserved(tmp_path: Path) -> None:
    spec = {"repo_key": "alias", "omit_raw_repo": True}
    snap: dict[str, Any] = {}
    tasks, bundle = _run(tmp_path, asks=(spec,), leads=(spec,), include=["alias"], snapshot=snap)
    session = next(
        json.loads(line)
        for line in bundle.splitlines()
        if json.loads(line).get("record_type") == "lead_sessions"
    )
    assert session["repo_key"] == "org/repo"
    assert session["raw"]["repo_key"] == "alias"
    assert snap["sessions"] == [("org/repo", "L")]
    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]

    excluded_snap: dict[str, Any] = {}
    _run(
        tmp_path,
        asks=(spec,),
        leads=(spec,),
        import_exclude=["alias"],
        snapshot=excluded_snap,
    )
    assert excluded_snap["sessions"] == []
    assert excluded_snap["events"] == []


def test_review_post_merge_candidate_uses_head_ref(tmp_path: Path) -> None:
    tasks, _ = _run(
        tmp_path,
        asks=({"ts": "2026-12-11T03:00:00+05:00", "branch": "wrong"},),
        leads=(
            {
                "started_at": "2026-12-11T02:00:00+05:00",
                "ended_at": "2026-12-11T05:00:00+05:00",
            },
        ),
        prs=(
            _pr(
                created_at="2026-12-10T21:00:00+05:00",
                merged_at="2026-12-10T22:00:00+05:00",
            ),
        ),
        commits=({},),
    )

    assert tasks["org/repo#1"]["hd_event_ids"] == ["unknown"]
    assert tasks["org/repo#1"]["lead_session_ids"] == ["unknown"]


def test_review_no_head_matched_ask_without_lead_not_borrowing(tmp_path: Path) -> None:
    tasks, _ = _run(
        tmp_path,
        asks=({"lead_session": ""},),
        leads=({"session_id": "unrelated"},),
        prs=(_pr(head_ref=""),),
    )

    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]
    assert tasks["org/repo#1"]["lead_session_ids"] == ["unknown"]


def test_review_malformed_origin_does_not_break_export(tmp_path: Path) -> None:
    tasks, bundle = _run(tmp_path, origin="https://[invalid/org/repo.git")

    assert _event_ids(bundle) == ["remote-ask"]
    assert tasks["org/repo#1"]["hd_event_ids"] == ["unknown"]


def test_repeated_import_child_explicit_other_repo_preserved(tmp_path: Path) -> None:
    snap: dict[str, Any] = {}
    tasks, _ = _run(tmp_path, turns=({},), usages=({},), import_twice=True, snapshot=snap)

    assert snap["turns"] == [("other/repo", "child-text")]
    assert snap["usages"] == [("other/repo", "L")]
    assert snap["sessions"] == [("org/repo", "L")]
    assert tasks["org/repo#1"]["hd_event_ids"] == ["remote-ask"]
