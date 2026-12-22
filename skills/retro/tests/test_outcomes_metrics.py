from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from retrolib import metrics, schema, sync
from retrolib.store import RetroStore

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
COLLECT = SCRIPTS / "collect.py"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

SINCE = "2026-12-11T00:00:00+05:00"
UNTIL = "2026-12-19T00:00:00+05:00"
AS_OF = "2026-12-27T00:00:00+05:00"


def _write_jsonl(path: Path, lines: list[Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered = [
        line if isinstance(line, str) else json.dumps(line, ensure_ascii=False) for line in lines
    ]
    path.write_text("\n".join(rendered) + "\n", encoding="utf-8")
    return path


def _pi_message(
    entry_id: str,
    ts: str,
    role: str,
    text: str = "",
    *,
    model: str = "",
    usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": role,
        "content": [{"type": "text", "text": text}] if text else [],
    }
    if role == "assistant":
        message["model"] = model
        message["usage"] = usage or {"input": 10, "output": 5, "cacheRead": 1, "cacheWrite": 0}
    return {"type": "message", "id": entry_id, "timestamp": ts, "message": message}


def _pi_session_rows(
    session_id: str, cwd: str, started: str, messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    return [
        {"type": "session", "id": session_id, "timestamp": started, "cwd": cwd},
        *messages,
    ]


def _usage(
    session_id: str,
    entry_id: str,
    ts: str,
    *,
    source: str = "pi_session",
    harness: str = "pi",
    role: str = "lead",
    model: str = "m1",
    cost: float | None = None,
    ask_id: str = "",
    host: str = "test-host",
) -> dict[str, Any]:
    return {
        "host": host,
        "session_id": session_id,
        "entry_id": entry_id,
        "source": source,
        "harness": harness,
        "role": role,
        "repo_key": "org/repo",
        "ts": ts,
        "model": model,
        "input_tokens": 100,
        "output_tokens": 10,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
        "cost_usd": cost,
        "priced": 1 if cost is not None else 0,
        "ask_id": ask_id,
    }


def _ask(
    event_id: str,
    ts: str,
    *,
    final_outcome: str = "",
    status: str = "STATUS: done",
    ask_id: str = "",
    raw: dict[str, Any] | None = None,
    host: str = "test-host",
    repo_key: str = "org/repo",
) -> dict[str, Any]:
    raw_value: dict[str, Any] = dict(raw or {})
    raw_value.setdefault("event_id", event_id)
    return {
        "host": host,
        "event_id": event_id,
        "event": "ask",
        "ts": ts,
        "lead_session": "lead-pi",
        "repo_key": repo_key,
        "repo_root": repo_key,
        "branch": "main",
        "name": "w1",
        "role": "worker",
        "harness": "pi",
        "slot": "w1",
        "model": "m1",
        "thinking": "",
        "review_id": "",
        "ask_id": ask_id,
        "status": status,
        "final_outcome": final_outcome,
        "kind": "",
        "text": "",
        "raw": raw_value,
    }


def _run_collect(
    *args: str, env_overrides: dict[str, str] | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, str(COLLECT), *args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        timeout=120,
    )


def _run_git(repo: Path, *args: str, when: str | None = None) -> None:
    env = dict(os.environ)
    if when is not None:
        env["GIT_AUTHOR_DATE"] = when
        env["GIT_COMMITTER_DATE"] = when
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
        ["git", "init", "-b", "main", str(path)], check=True, capture_output=True, text=True
    )
    _run_git(path, "config", "user.email", "test@example.invalid")
    _run_git(path, "config", "user.name", "Test")
    _run_git(path, "config", "commit.gpgsign", "false")
    _run_git(path, "remote", "add", "origin", "https://github.com/org/repo.git")
    return path


def _commit(repo: Path, subject: str, when: str) -> None:
    _run_git(repo, "add", "-A")
    _run_git(repo, "commit", "-m", subject, when=when)


def test_r1_economics_autonomy_and_stale_host(tmp_path: Path) -> None:
    store = RetroStore(tmp_path / "retro.db")
    try:
        store.upsert_lead_sessions(
            [
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "lead-pi",
                    "role": "lead",
                    "repo_key": "org/repo",
                    "started_at": "2026-12-09T09:00:00+05:00",
                    "ended_at": "2026-12-12T09:00:00+05:00",
                    "models": ["m1", "m2"],
                    "compactions": 1,
                    "human_turns": 2,
                },
                {
                    "host": "test-host",
                    "harness": "agy",
                    "session_id": "lead-agy",
                    "role": "lead",
                    "repo_key": "org/repo",
                    "started_at": "2026-12-13T09:00:00+05:00",
                    "ended_at": "2026-12-13T10:00:00+05:00",
                    "models": ["agy-m"],
                    "compactions": 0,
                    "human_turns": 1,
                },
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "worker-brief",
                    "role": "hd_worker",
                    "repo_key": "org/repo",
                    "started_at": "2026-12-14T09:00:00+05:00",
                    "ended_at": "2026-12-14T10:00:00+05:00",
                },
            ]
        )
        store.upsert_usage_entries(
            [
                _usage("lead-pi", "p1", "2026-12-10T12:00:00+05:00", model="m1", cost=2.00),
                _usage("lead-pi", "p2", "2026-12-12T09:00:00+05:00", model="m2", cost=1.00),
                _usage(
                    "lead-agy",
                    "a1",
                    "2026-12-13T09:00:00+05:00",
                    source="agy",
                    harness="agy",
                    model="agy-m",
                    cost=None,
                ),
                _usage(
                    "worker-c",
                    "e-before",
                    "2026-12-10T23:50:00+05:00",
                    source="pi_session",
                    role="hd_worker",
                    cost=0.20,
                    ask_id="ask-c",
                ),
                _usage(
                    "worker-c",
                    "e-after",
                    "2026-12-11T00:10:00+05:00",
                    source="pi_session",
                    role="hd_worker",
                    cost=0.30,
                    ask_id="ask-c",
                ),
                _usage(
                    "worker-brief",
                    "b1",
                    "2026-12-14T09:30:00+05:00",
                    role="hd_worker",
                    cost=0.40,
                ),
                _usage(
                    "worker-d",
                    "d1",
                    "2026-12-12T10:00:00+05:00",
                    role="hd_worker",
                    ask_id="ask-d",
                ),
                _usage(
                    "worker-e",
                    "e1",
                    "2026-12-13T10:00:00+05:00",
                    role="hd_worker",
                    ask_id="ask-e",
                ),
                _usage(
                    "worker-f",
                    "f1",
                    "2026-12-14T10:00:00+05:00",
                    role="hd_worker",
                    ask_id="ask-f",
                ),
            ]
        )
        store.upsert_usage_entries(
            [
                _usage(
                    "worker-c",
                    "e-before",
                    "2026-12-10T23:50:00+05:00",
                    source="hd_journal",
                    role="hd_worker",
                    cost=0.20,
                    ask_id="ask-c",
                ),
                _usage(
                    "worker-c",
                    "e-after",
                    "2026-12-11T00:10:00+05:00",
                    source="hd_journal",
                    role="hd_worker",
                    cost=0.30,
                    ask_id="ask-c",
                ),
                _usage(
                    "worker-c",
                    "e-after",
                    "2026-12-11T00:10:00+05:00",
                    source="hd_pi_session",
                    role="hd_worker",
                    cost=0.30,
                    ask_id="ask-c",
                ),
            ]
        )
        worker_c_rows = store.conn.execute(
            "SELECT entry_id, source FROM usage_entries "
            "WHERE session_id='worker-c' ORDER BY ts, entry_id"
        ).fetchall()
        assert worker_c_rows == [("e-before", "hd_journal"), ("e-after", "hd_journal")]

        store.upsert_hd_events(
            [
                _ask(
                    "ask-c-event",
                    "2026-12-10T23:55:00+05:00",
                    final_outcome="ok",
                    ask_id="ask-c",
                    raw={
                        "check_exit": "0",
                        "attempts": [
                            {
                                "session_id": "worker-c",
                                "usage_entries": [
                                    {
                                        "session_uuid": "worker-c",
                                        "entry_id": "e-before",
                                        "ts": "2026-12-10T23:50:00+05:00",
                                    },
                                    {
                                        "session_uuid": "worker-c",
                                        "entry_id": "e-after",
                                        "ts": "2026-12-11T00:10:00+05:00",
                                    },
                                ],
                            }
                        ],
                        "model_s": 12,
                        "gates_s": 3,
                        "gate_timings": {"check_s": 1, "scope_s": 1, "claims_s": 0, "red_s": 1},
                    },
                ),
                _ask(
                    "ask-mid-event",
                    "2026-12-12T11:00:00+05:00",
                    final_outcome="",
                    ask_id="ask-mid",
                    raw={
                        "attempts": [
                            {"session_id": "worker-missing", "session_file": "/tmp/missing.jsonl"}
                        ]
                    },
                ),
                _ask(
                    "ask-d-event",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="fail",
                    ask_id="ask-d",
                    raw={
                        "check_exit": "1",
                        "attempts": [{"session_id": "worker-d"}],
                    },
                ),
                _ask(
                    "ask-e-event",
                    "2026-12-13T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id="ask-e",
                    raw={
                        "check_exit": "0",
                        "attempts": [{"session_id": "worker-e"}],
                    },
                ),
                {
                    "host": "test-host",
                    "event_id": "note-e-event",
                    "event": "note",
                    "ts": "2026-12-13T10:05:00+05:00",
                    "lead_session": "lead-pi",
                    "repo_key": "org/repo",
                    "ask_id": "ask-e",
                    "text": "checked",
                    "raw": {"event_id": "note-e-event", "text": "checked"},
                },
                _ask(
                    "ask-f-event",
                    "2026-12-14T10:00:00+05:00",
                    final_outcome="provider_error",
                    status="STATUS: provider_error",
                    ask_id="ask-f",
                    raw={"provider_errors": ["boom"], "attempts": [{"session_id": "worker-f"}]},
                ),
            ]
        )
        store.record_source(
            "remote-off",
            "remote_ssh",
            "offline",
            last_synced_at="2026-12-10T00:00:00+05:00",
            error="ssh down",
        )

        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        leads = report["leads"]
        workers = report["hd_workers"]
        assert leads["cost_usd_known"] == pytest.approx(1.00)
        assert leads["price_coverage_pct"] == pytest.approx(50.0)
        assert workers["cost_usd_known"] == pytest.approx(0.70)
        assert workers["unpriced_or_missing_usage_asks"] == 1
        assert workers["price_coverage_pct"] < 100.0
        assert report["autonomy_rate"] == pytest.approx(0.5)
        autonomy = report["human_attention"]["autonomy"]
        assert autonomy["ok"] == 1
        assert autonomy["fail"] == 1
        assert autonomy["provider_error"] == 1
        assert autonomy["unknown_legacy"] == 1
        assert report["economics"]["health"]["provider_errors"] == 1
        stale = report["stale_hosts"]
        assert len(stale) == 1
        assert stale[0]["host"] == "remote-off"
        assert stale[0]["last_synced_at"]
        assert "2026-12-09" in stale[0]["last_synced_at"]
        assert schema.normalize_repo_key("org/repo") == "org/repo"
        markdown = metrics.render_markdown(report)
        assert "Autonomy" in markdown
        assert "remote-off" in markdown
    finally:
        store.close()


def test_r2_packet_budget_tasks_and_truncation(tmp_path: Path) -> None:
    store = RetroStore(tmp_path / "retro.db")
    try:
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 10,
                    "title": "Clean feature",
                    "state": "merged",
                    "merge_commit_sha": "merge10",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [5],
                    "created_at": "2026-12-11T09:00:00+05:00",
                    "merged_at": "2026-12-11T20:00:00+05:00",
                    "closed_at": "2026-12-11T20:00:00+05:00",
                },
                {
                    "repo_key": "org/repo",
                    "number": 11,
                    "title": "Squash feature",
                    "state": "merged",
                    "merge_commit_sha": "merge11",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-13T09:00:00+05:00",
                    "merged_at": "2026-12-14T09:00:00+05:00",
                    "closed_at": "2026-12-14T09:00:00+05:00",
                },
                {
                    "repo_key": "org/other",
                    "number": 12,
                    "title": "Lonely PR",
                    "state": "open",
                    "merge_commit_sha": "",
                    "changed_files": ["src/other.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-15T09:00:00+05:00",
                },
            ]
        )
        store.upsert_git_commits(
            [
                {
                    "repo_key": "org/repo",
                    "sha": "fixsha11",
                    "ts": "2026-12-15T10:00:00+05:00",
                    "subject": "fix: handle null in app",
                    "changed_files": ["src/app.py"],
                }
            ]
        )
        events: list[dict[str, Any]] = [
            _ask(
                "ask-clean-event",
                "2026-12-11T10:00:00+05:00",
                final_outcome="ok",
                ask_id="ask-clean",
                raw={"check_exit": "0", "attempts": [{"session_id": "worker-clean"}]},
            )
        ]
        for index in range(500):
            minute = index % 60
            hour = 1 + (index // 60) % 20
            events.append(
                _ask(
                    f"anom-{index:04d}",
                    f"2026-12-12T{hour:02d}:{minute:02d}:00+05:00",
                    final_outcome="ok",
                    ask_id=f"anom-{index:04d}",
                    raw={
                        "autofix": 1,
                        "autofix_history": [{"round": 1, "causes": ["check"]}],
                        "check_exit": "0",
                    },
                )
            )
        store.upsert_hd_events(events)

        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=16384)
        packet_second = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=16384)
        assert len(json.dumps(packet).encode("utf-8")) <= 16384
        assert json.dumps(packet, sort_keys=True) == json.dumps(packet_second, sort_keys=True)
        assert packet["truncated_counts"]["anomalies"] > 0
        assert packet["report"]["merged_prs"] == 2
        assert packet["report"]["outcomes"]["merged_prs"] == 2
        tasks = packet["tasks"]
        by_pr = {str(task.get("pr_id")): task for task in tasks}
        clean = by_pr["org/repo#10"]
        assert clean["outcome"] == "clean_merged"
        assert clean["issue_ids"] == [5]
        assert clean["merge_commit_sha"] == "merge10"
        assert clean["changed_files"] == ["src/app.py"]
        assert "ask-clean-event" in clean["hd_event_ids"]
        assert by_pr["org/repo#11"]["outcome"] == "implicit_rework"
        assert by_pr["org/other#12"]["hd_event_ids"] == ["unknown"]
    finally:
        store.close()


def test_trap_compare_prev_missing_on_current_only_db(tmp_path: Path) -> None:
    store = RetroStore(tmp_path / "retro.db")
    try:
        store.upsert_usage_entries(
            [_usage("lead-pi", "p2", "2026-12-12T09:00:00+05:00", cost=1.00)]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF, compare_prev=True)
        assert report["prev_window_coverage"] == "missing"
        comparison = report["comparison"]
        assert comparison["prev_window_coverage"] == "missing"
        assert comparison["deltas"]["merged_prs"] is None
        assert comparison["deltas"]["leads_cost_usd_known"] is None
    finally:
        store.close()


def _cfg_dict(tmp_path: Path, root_name: str, host: str, **extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "host": host,
        "paths": {
            "hd_cache": str(tmp_path / root_name / "hd-cache"),
            "pi_sessions": str(tmp_path / root_name / "pi-sessions"),
            "agy_dir": str(tmp_path / root_name / "agy"),
            "codex_dir": str(tmp_path / root_name / "codex"),
            "opencode_db": str(tmp_path / root_name / "opencode" / "opencode.db"),
            "retro_log": str(tmp_path / root_name / "llstack" / "retro-log.jsonl"),
        },
    }
    base.update(extra)
    return base


def _journal_ask(
    event_id: str, ts: str, session_id: str, entry_id: str, cost: float, repo: Path
) -> dict[str, Any]:
    return {
        "v": 2,
        "event_id": event_id,
        "event": "ask",
        "ts": ts,
        "project": str(repo),
        "model": "m1",
        "ask_id": event_id,
        "final_outcome": "ok",
        "status": "STATUS: done",
        "check_exit": "0",
        "attempts": [
            {
                "session_id": session_id,
                "session_file": f"/tmp/{session_id}.jsonl",
                "usage_entries": [
                    {
                        "session_uuid": session_id,
                        "entry_id": entry_id,
                        "ts": ts,
                        "model": "m1",
                        "input": 100,
                        "output": 10,
                        "cost_usd": cost,
                    }
                ],
            }
        ],
    }


def _make_lead_pi(
    path: Path, session_id: str, repo: Path, prev_cost: float, curr_cost: float
) -> None:
    def usage(cost: float) -> dict[str, Any]:
        return {"input": 100, "output": 10, "cacheRead": 0, "cacheWrite": 0, "cost": cost}

    _write_jsonl(
        path,
        _pi_session_rows(
            session_id,
            str(repo),
            "2026-12-05T09:00:00+05:00",
            [
                _pi_message("u-prev", "2026-12-05T09:01:00+05:00", "user", "prev question"),
                _pi_message(
                    "a-prev",
                    "2026-12-05T09:02:00+05:00",
                    "assistant",
                    "prev answer",
                    model="m1",
                    usage=usage(prev_cost),
                ),
                _pi_message("u-curr", "2026-12-13T09:01:00+05:00", "user", "current question"),
                _pi_message(
                    "a-curr",
                    "2026-12-13T09:02:00+05:00",
                    "assistant",
                    "current answer",
                    model="m2",
                    usage=usage(curr_cost),
                ),
            ],
        ),
    )


def test_r3_fresh_db_sync_compare_prev_then_report(tmp_path: Path) -> None:
    repo_root = tmp_path / "repos"
    repo = _init_repo(repo_root / "repo")
    app = repo / "src" / "app.py"
    app.parent.mkdir(parents=True, exist_ok=True)
    orig = "".join(f"orig{i}\n" for i in range(1, 6))
    app.write_text(orig, encoding="utf-8")
    _commit(repo, "initial", "2026-12-01T10:00:00+05:00")
    app.write_text(orig + "".join(f"a{i}\n" for i in range(1, 11)), encoding="utf-8")
    _commit(repo, "A cohort", "2026-12-18T10:00:00+05:00")
    app.write_text(
        orig + "".join(f"b{i}\n" for i in range(1, 5)) + "".join(f"a{i}\n" for i in range(5, 11)),
        encoding="utf-8",
    )
    _commit(repo, "B replace", "2026-12-20T10:00:00+05:00")
    app.write_text(
        orig + "".join(f"b{i}\n" for i in range(1, 5)) + "".join(f"a{i}\n" for i in range(7, 11)),
        encoding="utf-8",
    )
    _commit(repo, "C delete", "2026-12-26T10:00:00+05:00")

    local_root = "local"
    _write_jsonl(
        tmp_path / local_root / "hd-cache" / "journal.jsonl",
        [
            _journal_ask(
                "local-prev-ask",
                "2026-12-05T10:00:00+05:00",
                "local-worker-prev",
                "lp1",
                0.50,
                repo,
            ),
            _journal_ask(
                "local-curr-ask",
                "2026-12-12T10:00:00+05:00",
                "local-worker-curr",
                "lc1",
                0.25,
                repo,
            ),
        ],
    )
    _make_lead_pi(
        tmp_path / local_root / "pi-sessions" / "proj" / "lead.jsonl",
        "local-lead",
        repo,
        2.00,
        1.00,
    )
    _write_jsonl(
        tmp_path / local_root / "llstack" / "retro-log.jsonl",
        [
            {
                "date": "2026-12-08T10:00:00+05:00",
                "repo": "org/repo",
                "applied": [{"what": "prior local fix", "ref": "prior-local"}],
                "rejected": [],
                "open": [],
            },
            {
                "date": "2026-12-15T10:00:00+05:00",
                "repo": "org/repo",
                "applied": [{"what": "current local fix", "ref": "curr-local"}],
                "rejected": [],
                "open": [],
            },
        ],
    )

    remote_cfg_dict = _cfg_dict(tmp_path, "remote-home", "fake-remote")
    remote_db = tmp_path / "remote.db"
    remote_cfg_dict["db_path"] = str(remote_db)
    remote_config_path = tmp_path / "remote-config.json"
    remote_config_path.write_text(json.dumps(remote_cfg_dict), encoding="utf-8")
    _write_jsonl(
        tmp_path / "remote-home" / "hd-cache" / "journal.jsonl",
        [
            _journal_ask(
                "remote-prev-ask",
                "2026-12-04T10:00:00+05:00",
                "remote-worker-prev",
                "rp1",
                0.50,
                repo,
            ),
            _journal_ask(
                "remote-curr-ask",
                "2026-12-12T11:00:00+05:00",
                "remote-worker-curr",
                "rc1",
                0.25,
                repo,
            ),
        ],
    )
    _make_lead_pi(
        tmp_path / "remote-home" / "pi-sessions" / "proj" / "lead.jsonl",
        "remote-lead",
        repo,
        0.50,
        0.25,
    )
    _write_jsonl(
        tmp_path / "remote-home" / "llstack" / "retro-log.jsonl",
        [
            {
                "date": "2026-12-06T10:00:00+05:00",
                "repo": "org/repo",
                "applied": [{"what": "prior remote fix", "ref": "prior-remote"}],
                "rejected": [],
                "open": [],
            }
        ],
    )
    remote_cfg = sync.load_config(remote_config_path)
    remote_store = RetroStore(remote_db)
    try:
        sync.sync_local(remote_store, remote_cfg, "2026-12-01T00:00:00+05:00")
    finally:
        remote_store.close()

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    ssh_script = fake_bin / "ssh"
    collect_literal = repr(str(COLLECT))
    remote_literal = repr(str(remote_config_path))
    ssh_script.write_text(
        "#!/usr/bin/env python3\n"
        "import subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "idx = args.index('export')\n"
        f"base = [sys.executable, {collect_literal}, 'export']\n"
        f"base += ['--config', {remote_literal}, '--host', 'fake-remote']\n"
        "sys.exit(subprocess.run(base + args[idx + 1:]).returncode)\n",
        encoding="utf-8",
    )
    ssh_script.chmod(0o755)

    main_db = tmp_path / "main.db"
    config_dict = _cfg_dict(tmp_path, local_root, "test-host")
    config_dict["db_path"] = str(main_db)
    config_dict["repo_roots"] = [str(repo_root)]
    config_dict["remotes"] = [
        {
            "name": "fake-remote",
            "ssh": "fake@example.invalid",
            "collector_cmd": f"python3 {COLLECT}",
        }
    ]
    config_path = tmp_path / "custom_roots.json"
    config_path.write_text(json.dumps(config_dict), encoding="utf-8")

    env = {
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
        "XDG_CONFIG_HOME": str(tmp_path / "empty-xdg"),
    }
    sync_run = _run_collect(
        "sync",
        "--config",
        str(config_path),
        "--since",
        SINCE,
        "--until",
        UNTIL,
        "--compare-prev",
        "--db",
        str(main_db),
        "--no-gh",
        env_overrides=env,
    )
    assert sync_run.returncode == 0, sync_run.stderr + sync_run.stdout

    packet_path = tmp_path / "packet.json"
    report_run = _run_collect(
        "report",
        "--db",
        str(main_db),
        "--since",
        SINCE,
        "--until",
        UNTIL,
        "--as-of",
        "2027-01-02T00:00:00+05:00",
        "--compare-prev",
        "--format",
        "json",
        "--packet-out",
        str(packet_path),
        env_overrides=env,
    )
    assert report_run.returncode == 0, report_run.stderr + report_run.stdout
    report = json.loads(report_run.stdout)
    assert report["prev_window_coverage"] == "complete"
    assert report["keep_rate_7d_pct"] == pytest.approx(60.0)
    assert report["keep_rate_14d_pct"] == pytest.approx(40.0)
    assert report["outcomes"]["keep_rate_7d_pct"] == pytest.approx(60.0)
    assert report["leads"]["cost_usd_known"] == pytest.approx(1.25)
    assert report["comparison"]["deltas"]["leads_cost_usd_known"] == pytest.approx(-1.25)
    prior_applied = report["comparison"]["prior_retro_applied"]
    prior_text = json.dumps(prior_applied)
    assert "prior local fix" in prior_text
    assert packet_path.is_file()
    packet = json.loads(packet_path.read_text(encoding="utf-8"))
    assert packet["report"]["prev_window_coverage"] == "complete"
    assert packet["report"]["keep_rate_7d_pct"] == pytest.approx(60.0)


def test_r4_offline_remote_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "main.db"
    store = RetroStore(db_path)
    try:
        store.upsert_usage_entries(
            [
                _usage(
                    "remote-lead",
                    "r1",
                    "2026-12-12T09:00:00+05:00",
                    host="fake-remote",
                    cost=0.25,
                )
            ]
        )
        store.record_source(
            "fake-remote",
            "remote_ssh",
            "offline",
            last_synced_at="2026-12-01T00:00:00Z",
            error="ssh down",
        )
    finally:
        store.close()

    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir(parents=True, exist_ok=True)
    ssh_script = fake_bin / "ssh"
    ssh_script.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    ssh_script.chmod(0o755)

    config_dict = _cfg_dict(tmp_path, "local", "test-host")
    config_dict["remotes"] = [
        {"name": "fake-remote", "ssh": "fake@example.invalid", "collector_cmd": "python3 x.py"}
    ]
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config_dict), encoding="utf-8")

    run = _run_collect(
        "sync",
        "--config",
        str(config_path),
        "--since",
        SINCE,
        "--until",
        UNTIL,
        "--db",
        str(db_path),
        "--no-git",
        "--no-gh",
        env_overrides={
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '')}",
            "XDG_CONFIG_HOME": str(tmp_path / "empty-xdg"),
        },
    )
    assert run.returncode == 0, run.stderr + run.stdout
    store = RetroStore(db_path)
    try:
        row = store.conn.execute(
            "SELECT session_id, cost_usd FROM usage_entries WHERE host='fake-remote'"
        ).fetchall()
        assert row == [("remote-lead", pytest.approx(0.25))]
        source = store.conn.execute(
            "SELECT status, last_synced_at FROM sources "
            "WHERE host='fake-remote' AND source='remote_ssh'"
        ).fetchone()
        assert source is not None
        assert source[0] == "offline"
        assert source[1] == "2026-12-01T00:00:00.000000Z"
    finally:
        store.close()


def test_r4_copied_skill_standalone_report(tmp_path: Path) -> None:
    copied_root = tmp_path / "isolated"
    copied_skill = copied_root / "retro"
    shutil.copytree(
        SKILL,
        copied_skill,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    db_path = tmp_path / "empty.db"
    store = RetroStore(db_path)
    store.close()
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env["XDG_CONFIG_HOME"] = str(tmp_path / "empty-xdg")
    copied_collect = copied_skill / "scripts" / "collect.py"
    run = subprocess.run(
        [sys.executable, str(copied_collect), "report", "--db", str(db_path), "--format", "json"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(copied_root),
        timeout=120,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    report = json.loads(run.stdout)
    assert report["keep_rate_7d_pct"] is None
    assert report["price_coverage_pct"] is None
    assert report["leads"]["price_coverage_pct"] is None
    assert report["hd_workers"]["price_coverage_pct"] is None


def test_rf1_gitlab_checkout_and_specs_not_passed_to_github(tmp_path: Path) -> None:
    import collect as collect_mod

    gitlab_repo = _init_repo(tmp_path / "gitlab-repo")
    _run_git(
        gitlab_repo,
        "remote",
        "set-url",
        "origin",
        "https://gitlab.example.invalid/team/private.git",
    )
    github_repo = _init_repo(tmp_path / "github-repo")
    _run_git(github_repo, "remote", "set-url", "origin", "https://github.com/org/repo.git")
    store = RetroStore(tmp_path / "retro.db")
    try:
        store.upsert_repo_checkouts(
            [
                {"repo_key": "team/private", "repo_path": str(gitlab_repo)},
                {"repo_key": "org/repo", "repo_path": str(github_repo)},
            ]
        )
        slugs = collect_mod._github_slugs({}, store)
        assert "team/private" not in slugs
        assert "org/repo" in slugs
        cfg_slugs = collect_mod._github_slugs(
            {
                "github_repos": [
                    "https://gitlab.example.invalid/team/private.git",
                    "https://github.com/org/ok.git",
                    "org/plain",
                ]
            },
            store,
        )
        assert "team/private" not in cfg_slugs
        assert "org/ok" in cfg_slugs
        assert "org/plain" in cfg_slugs
    finally:
        store.close()


def test_rf2_packet_budget_empty_compare_and_tiny(tmp_path: Path) -> None:
    packet_path = tmp_path / "pkt.json"
    run = _run_collect(
        "report",
        "--since",
        SINCE,
        "--until",
        UNTIL,
        "--db",
        ":memory:",
        "--compare-prev",
        "--packet-out",
        str(packet_path),
        "--max-packet-bytes",
        "16384",
    )
    assert run.returncode == 0, run.stderr + run.stdout
    assert packet_path.is_file()
    assert packet_path.stat().st_size <= 16384

    tiny_path = tmp_path / "pkt-tiny.json"
    tiny = _run_collect(
        "report",
        "--since",
        SINCE,
        "--until",
        UNTIL,
        "--db",
        ":memory:",
        "--packet-out",
        str(tiny_path),
        "--max-packet-bytes",
        "1024",
    )
    assert tiny.returncode != 0
    assert not tiny_path.exists() or tiny_path.stat().st_size <= 1024

    store = RetroStore(":memory:")
    try:
        report = metrics.compute_report(store, SINCE, UNTIL, compare_prev=True)
        with pytest.raises(ValueError):
            metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=1024)
    finally:
        store.close()


def test_rf3_checkout_path_join_canonical_repo(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repos" / "repo"
    store = RetroStore(tmp_path / "retro.db")
    try:
        store.upsert_repo_checkouts({"repo_key": "org/repo", "repo_path": str(repo_dir)})
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 1,
                    "title": "Feature",
                    "state": "merged",
                    "merge_commit_sha": "abc",
                    "changed_files": ["a.py"],
                    "closing_issues": [],
                    "head_ref": "feature",
                    "created_at": "2026-12-11T09:00:00+05:00",
                    "merged_at": "2026-12-12T09:00:00+05:00",
                },
                {
                    "repo_key": "org/other",
                    "number": 2,
                    "title": "Other",
                    "state": "merged",
                    "merge_commit_sha": "def",
                    "changed_files": ["b.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-11T09:00:00+05:00",
                    "merged_at": "2026-12-12T09:00:00+05:00",
                },
            ]
        )
        event = _ask(
            "ask-path-event",
            "2026-12-12T10:00:00+05:00",
            final_outcome="ok",
            ask_id="ask-path",
            repo_key="repo",
            raw={
                "project": str(repo_dir),
                "repo_root": str(repo_dir),
                "attempts": [{"session_id": "worker-path"}],
            },
        )
        event = dict(event, repo_root=str(repo_dir), branch="feature", lead_session="L")
        store.upsert_hd_events([event])
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=262144)
        by_pr = {str(task.get("pr_id")): task for task in packet["tasks"]}
        assert by_pr["org/repo#1"]["hd_event_ids"] == ["ask-path-event"]
        assert by_pr["org/repo#1"]["lead_session_ids"] == ["L"]
        assert by_pr["org/other#2"]["hd_event_ids"] == ["unknown"]
    finally:
        store.close()


def test_rf4_usage_matching_same_session_and_settled_ask() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_hd_events(
            [
                _ask(
                    "a",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id="a",
                    raw={"attempts": [{"session_id": "s"}]},
                ),
                _ask(
                    "b",
                    "2026-12-12T11:00:00+05:00",
                    final_outcome="ok",
                    ask_id="b",
                    raw={"attempts": [{"session_id": "s"}]},
                ),
            ]
        )
        store.upsert_usage_entries(
            _usage("s", "e1", "2026-12-12T11:00:00+05:00", role="hd_worker", cost=1.0, ask_id="b")
        )
        workers = metrics.compute_report(store, SINCE, UNTIL)["hd_workers"]
        assert workers["unpriced_or_missing_usage_asks"] == 1
        assert workers["price_coverage_pct"] == pytest.approx(50.0)
    finally:
        store.close()

    store = RetroStore(":memory:")
    try:
        store.upsert_hd_events(
            [
                _ask(
                    "x",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id="x",
                    raw={"attempts": []},
                ),
                _ask(
                    "y",
                    "2026-12-12T11:00:00+05:00",
                    final_outcome="ok",
                    ask_id="y",
                    raw={"attempts": [{"session_id": "sy"}]},
                ),
            ]
        )
        store.upsert_usage_entries(
            _usage("sy", "e1", "2026-12-12T11:00:00+05:00", role="hd_worker", cost=0.5, ask_id="y")
        )
        workers = metrics.compute_report(store, SINCE, UNTIL)["hd_workers"]
        assert workers["unpriced_or_missing_usage_asks"] == 1
    finally:
        store.close()


def test_rf5_export_include_exclude_and_sync_remote(tmp_path: Path) -> None:
    db_path = tmp_path / "main.db"
    store = RetroStore(db_path)
    try:
        store.upsert_hd_events(
            [
                _ask(
                    f"ev-{name}",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id=f"ask-{name}",
                    repo_key=name,
                )
                for name in ("org/repo", "org/other", "org/secret")
            ]
        )
    finally:
        store.close()

    cfg = _cfg_dict(
        tmp_path,
        "local",
        "test-host",
        include_repos=["org/repo", "org/other"],
        exclude_repos=["org/secret"],
    )
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")

    def export_events(*extra: str) -> list[str]:
        run = _run_collect(
            "export",
            "--config",
            str(config_path),
            "--db",
            str(db_path),
            "--since",
            SINCE,
            *extra,
        )
        assert run.returncode == 0, run.stderr + run.stdout
        records = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
        assert records[-1]["record_type"] == "bundle_end"
        return [str(r.get("event_id") or "") for r in records[:-1]]

    assert export_events("--include-repo", "org/repo", "--exclude-repo", "org/secret") == [
        "ev-org/repo"
    ]

    plain_cfg = _cfg_dict(tmp_path, "local", "test-host")
    plain_path = tmp_path / "plain.json"
    plain_path.write_text(json.dumps(plain_cfg), encoding="utf-8")
    config_path = plain_path
    assert export_events("--include-repo", "org/other") == ["ev-org/other"]

    remote_store = RetroStore(":memory:")
    try:

        def runner(cmd: list[str], timeout: float = 30.0) -> subprocess.CompletedProcess[str]:
            idx = cmd.index("export")
            return _run_collect(
                "export", "--config", str(plain_path), "--db", str(db_path), *cmd[idx + 1 :]
            )

        result = sync.sync_remote(
            remote_store,
            {"name": "h", "ssh": "x", "collector_cmd": "python3 collect.py"},
            SINCE,
            config={
                "host": "test-host",
                "include_repos": ["org/repo"],
                "exclude_repos": ["org/secret"],
            },
            runner=runner,
        )
        assert result["status"] == "ok"
        assert result["record_count"] >= 1
    finally:
        remote_store.close()


def test_rf6_export_fresh_remote_ingests_journal(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    _write_jsonl(
        tmp_path / "local" / "hd-cache" / "journal.jsonl",
        [_journal_ask("fresh-ask", "2026-12-12T10:00:00+05:00", "w1", "e1", 0.5, repo_dir)],
    )
    cfg = _cfg_dict(tmp_path, "local", "test-host")
    db_path = tmp_path / "fresh.db"
    cfg["db_path"] = str(db_path)
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    run = _run_collect("export", "--config", str(config_path), "--since", SINCE)
    assert run.returncode == 0, run.stderr + run.stdout
    records = [json.loads(line) for line in run.stdout.splitlines() if line.strip()]
    assert records[-1]["record_type"] == "bundle_end"
    assert records[-1]["record_count"] >= 1
    assert "fresh-ask" in {str(r.get("event_id") or "") for r in records}


def test_rf7_partial_remote_and_current_only_created_pr() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_hd_events(
            _ask("x", "2026-12-05T10:00:00+05:00", final_outcome="ok", ask_id="x")
        )
        store.record_source("test-host", "hd", "ok", cursor="2026-12-03T00:00:00+05:00")
        store.record_source("other", "remote_ssh", "ok", cursor=SINCE)
        report = metrics.compute_report(store, SINCE, UNTIL, compare_prev=True)
        assert report["prev_window_coverage"] == "partial"
    finally:
        store.close()

    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            {
                "repo_key": "org/repo",
                "number": 1,
                "state": "merged",
                "merged_at": "2026-12-12T09:00:00+05:00",
                "created_at": "2026-12-09T09:00:00+05:00",
                "merge_commit_sha": "abc",
                "changed_files": ["a.py"],
                "closing_issues": [],
            }
        )
        store.record_source("test-host", "hd", "ok", cursor=SINCE)
        store.record_source("github.com", "github", "ok", cursor=UNTIL)
        report = metrics.compute_report(store, SINCE, UNTIL, compare_prev=True)
        assert report["prev_window_coverage"] == "missing"
        assert report["comparison"]["deltas"]["merged_prs"] is None
    finally:
        store.close()


def test_rf8_export_requires_valid_since(tmp_path: Path) -> None:
    cfg = _cfg_dict(tmp_path, "local", "test-host")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(cfg), encoding="utf-8")
    db_path = tmp_path / "main.db"
    missing = _run_collect("export", "--config", str(config_path), "--db", str(db_path))
    assert missing.returncode != 0
    assert "bundle_end" not in missing.stdout
    invalid = _run_collect(
        "export", "--config", str(config_path), "--db", str(db_path), "--since", "invalid-ts"
    )
    assert invalid.returncode != 0
    assert "bundle_end" not in invalid.stdout
    bad_lookback = _run_collect(
        "export",
        "--config",
        str(config_path),
        "--db",
        str(db_path),
        "--since",
        SINCE,
        "--lookback-since",
        "bogus",
    )
    assert bad_lookback.returncode != 0
    assert "bundle_end" not in bad_lookback.stdout


def test_rf9_prior_retro_applied_when_coverage_missing() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_retro_log_entries(
            {
                "host": "test-host",
                "entry_key": "r1",
                "ts": "2026-12-09T10:00:00+05:00",
                "date": "2026-12-09T10:00:00+05:00",
                "applied": ["prior change"],
            }
        )
        store.upsert_hd_events(
            {
                "host": "test-host",
                "event_id": "note-1",
                "event": "note",
                "ts": "2026-12-09T11:00:00+05:00",
                "text": "hi",
                "raw": {"event_id": "note-1", "text": "hi"},
            }
        )
        report = metrics.compute_report(store, SINCE, UNTIL, compare_prev=True)
        assert report["prev_window_coverage"] == "missing"
        assert report["comparison"]["deltas"]["merged_prs"] is None
        assert report["comparison"]["prior_retro_applied"] == ["prior change"]
    finally:
        store.close()


def test_rf10_worker_session_not_emitted_as_lead() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            {
                "repo_key": "org/repo",
                "number": 1,
                "state": "merged",
                "merged_at": "2026-12-12T09:00:00+05:00",
                "merge_commit_sha": "abc",
                "changed_files": ["a.py"],
                "closing_issues": [],
            }
        )
        store.upsert_lead_sessions(
            {
                "host": "test-host",
                "harness": "pi",
                "session_id": "worker",
                "role": "hd_worker",
                "repo_key": "org/repo",
                "started_at": "2026-12-12T09:00:00+05:00",
            }
        )
        report = metrics.compute_report(store, SINCE, UNTIL)
        packet = metrics.build_packet(store, report, SINCE, UNTIL)
        task = packet["tasks"][0]
        assert task["lead_session_ids"] == ["unknown"]
    finally:
        store.close()


def test_rf11_cross_window_pr_metadata_preserved() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            {
                "repo_key": "org/repo",
                "number": 1,
                "title": "Original fix",
                "state": "merged",
                "merged_at": "2026-12-10T09:00:00+05:00",
                "merge_commit_sha": "abc",
                "changed_files": ["a.py"],
                "closing_issues": [42],
            }
        )
        store.upsert_git_commits(
            {
                "repo_key": "org/repo",
                "sha": "def",
                "ts": "2026-12-12T09:00:00+05:00",
                "subject": "fix: bug",
                "changed_files": ["a.py"],
            }
        )
        report = metrics.compute_report(store, SINCE, UNTIL)
        packet = metrics.build_packet(store, report, SINCE, UNTIL)
        task = next(t for t in packet["tasks"] if t.get("pr_id") == "org/repo#1")
        assert task["outcome"] == "implicit_rework"
        assert task["merge_commit_sha"] == "abc"
        assert task["changed_files"] == ["a.py"]
        assert task["issue_ids"] == [42]
        assert task["title"] == "Original fix"
        assert task["state"] == "merged"
    finally:
        store.close()


def test_rf12_gate_roi_by_role_model_and_markdown() -> None:
    store = RetroStore(":memory:")
    try:
        event = _ask(
            "gate-ask",
            "2026-12-12T10:00:00+05:00",
            final_outcome="ok",
            ask_id="gate-ask",
            raw={
                "autofix": 1,
                "autofix_history": [{"causes": ["check"]}],
                "gate_timings": {"check_s": 9},
                "model_s": 20,
                "gates_s": 11,
                "red_skip_reason": "skipped",
                "check_timed_out": True,
                "check_exit": "0",
                "attempts": [{"session_id": "w-gate"}],
            },
        )
        event = dict(event, model="my-model", role="worker")
        store.upsert_hd_events([event])
        report = metrics.compute_report(store, SINCE, UNTIL)
        for bucket in (
            report["gates"]["by_model"]["my-model"],
            report["gates"]["by_role"]["worker"],
        ):
            assert bucket["autofix_cause_breakdown"]["check"] == 1
            assert bucket["check_timed_out_rate"] == pytest.approx(1.0)
            assert bucket["red_skip_reasons"] == {"skipped": 1}
            assert bucket["per_gate_timings"]["check_s"]["total_s"] == pytest.approx(9.0)
            assert bucket["model_s"]["total_s"] == pytest.approx(20.0)
            assert bucket["gates_s"]["total_s"] == pytest.approx(11.0)
        markdown = metrics.render_markdown(report)
        assert "my-model" in markdown
        assert "gate ROI by model" in markdown
        assert "gate ROI by role" in markdown
    finally:
        store.close()


def test_rf13_build_packet_binary_search(monkeypatch: pytest.MonkeyPatch) -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_hd_events(
            [
                _ask(
                    f"anom-{index:04d}",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id=f"anom-{index:04d}",
                    raw={"autofix": 1},
                )
                for index in range(1000)
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL)
        calls: list[int] = []
        original = metrics._packet_size

        def counting(packet: dict[str, Any]) -> int:
            calls.append(1)
            return original(packet)

        monkeypatch.setattr(metrics, "_packet_size", counting)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=16384)
        monkeypatch.setattr(metrics, "_packet_size", original)
        compact = len(
            json.dumps(packet, ensure_ascii=False, separators=(",", ":"), sort_keys=True).encode(
                "utf-8"
            )
        )
        assert compact <= 16384
        assert packet["truncated_counts"]["anomalies"] > 0
        assert len(calls) < 50
    finally:
        store.close()


def test_r2_disjoint_export_allowlists_and_failed_refresh(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    cfg_dict = _cfg_dict(tmp_path, "remote", "h")
    db_path = tmp_path / "remote.db"
    cfg_dict["db_path"] = str(db_path)
    cfg_dict["include_repos"] = ["repo"]
    cfg_path = tmp_path / "remote.json"
    cfg_path.write_text(json.dumps(cfg_dict), encoding="utf-8")
    _write_jsonl(
        tmp_path / "remote" / "hd-cache" / "journal.jsonl",
        [_journal_ask("first", "2026-12-12T10:00:00+05:00", "w1", "e1", 0.1, repo)],
    )
    store = RetroStore(db_path)
    try:
        store.upsert_hd_events(
            [_ask("old-secret", "2026-12-12T09:00:00+05:00", repo_key="org/secret", host="h")]
        )
    finally:
        store.close()

    normal = _run_collect(
        "export",
        "--config",
        str(cfg_path),
        "--since",
        "2026-12-11T00:00:00Z",
    )
    assert normal.returncode == 0, normal.stderr
    normal_records = [json.loads(line) for line in normal.stdout.splitlines() if line.strip()]
    assert [
        r.get("event_id") for r in normal_records[:-1] if r.get("record_type") == "hd_events"
    ] == ["first"]

    disjoint = _run_collect(
        "export",
        "--config",
        str(cfg_path),
        "--since",
        "2026-12-11T00:00:00Z",
        "--include-repo",
        "org/secret",
    )
    assert disjoint.returncode == 0, disjoint.stderr
    disjoint_records = [json.loads(line) for line in disjoint.stdout.splitlines() if line.strip()]
    assert len(disjoint_records) == 1
    assert disjoint_records[0]["record_type"] == "bundle_end"
    assert disjoint_records[0]["record_count"] == 0

    store = RetroStore(db_path)
    try:
        store.conn.execute(
            "CREATE TRIGGER fail_hd_insert BEFORE INSERT ON hd_events "
            "BEGIN SELECT RAISE(ABORT, 'disk full'); END;"
        )
        store.conn.commit()
    finally:
        store.close()
    _write_jsonl(
        tmp_path / "remote" / "hd-cache" / "journal.jsonl",
        [
            _journal_ask("first", "2026-12-12T10:00:00+05:00", "w1", "e1", 0.1, repo),
            _journal_ask("second", "2026-12-12T11:00:00+05:00", "w2", "e2", 0.1, repo),
        ],
    )
    failed = _run_collect(
        "export",
        "--config",
        str(cfg_path),
        "--since",
        "2026-12-11T00:00:00Z",
    )
    assert failed.returncode != 0
    assert "bundle_end" not in failed.stdout


def test_r2_checkout_relative_slug_and_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    store = RetroStore(":memory:")
    try:
        store.upsert_repo_checkouts([{"repo_key": "org/repo", "repo_path": str(repo)}])
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 1,
                    "title": "PR",
                    "state": "merged",
                    "merged_at": "2026-12-12T12:00:00+05:00",
                    "closed_at": "2026-12-12T12:00:00+05:00",
                }
            ]
        )
        store.upsert_hd_events(
            [
                _ask(
                    "unrelated",
                    "2026-12-12T10:00:00+05:00",
                    repo_key="org/unrelated",
                    final_outcome="ok",
                    raw={"repo_root": "org/unrelated"},
                )
            ]
        )
        store.upsert_lead_sessions(
            [
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "not-a-lead-here",
                    "role": "lead",
                    "repo_key": "org/unrelated",
                    "cwd": "org/unrelated",
                    "started_at": "2026-12-12T09:00:00+05:00",
                    "ended_at": "2026-12-12T10:00:00+05:00",
                }
            ]
        )
        monkeypatch.chdir(repo)
        report = metrics.compute_report(store, SINCE, UNTIL)
        packet = metrics.build_packet(store, report, SINCE, UNTIL)
        task = packet["tasks"][0]
        assert task["hd_event_ids"] == ["unknown"]
        assert task["lead_session_ids"] == ["unknown"]
    finally:
        store.close()


def test_r2_packet_preserves_stale_hosts_and_models_under_16k() -> None:
    store = RetroStore(":memory:")
    try:
        store.record_source(
            "remote-off",
            "remote_ssh",
            "offline",
            last_synced_at="2026-12-01T00:00:00Z",
            error="ssh down",
        )
        store.upsert_usage_entries(
            [_usage("s1", "e1", "2026-12-12T10:00:00+05:00", model="m1", cost=1.0)]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, compare_prev=True)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=16384)
        assert len(packet["report"]["stale_hosts"]) == 1
        assert "m1" in packet["report"]["leads"]["by_model"]
    finally:
        store.close()


def test_r2_usage_fallback_scoped_by_host() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_hd_events(
            [
                _ask(
                    "a-h1",
                    "2026-12-12T10:00:00+05:00",
                    host="h1",
                    ask_id="A",
                    final_outcome="ok",
                    raw={"attempts": [{"session_id": "s1"}]},
                ),
                _ask(
                    "a-h2",
                    "2026-12-12T10:00:00+05:00",
                    host="h2",
                    ask_id="A",
                    final_outcome="ok",
                    raw={"attempts": [{"session_id": "s2"}]},
                ),
            ]
        )
        store.upsert_usage_entries(
            [
                _usage(
                    "s1",
                    "e1",
                    "2026-12-12T10:00:00+05:00",
                    host="h1",
                    source="hd_pi_session",
                    role="hd_worker",
                    cost=0.1,
                    ask_id="",
                ),
                _usage(
                    "s2",
                    "e2",
                    "2026-12-12T10:00:00+05:00",
                    host="h2",
                    source="hd_journal",
                    role="hd_worker",
                    cost=0.1,
                    ask_id="A",
                ),
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL)
        assert report["hd_workers"]["unpriced_or_missing_usage_asks"] == 0
        assert report["hd_workers"]["price_coverage_pct"] == pytest.approx(100.0)
    finally:
        store.close()


def test_build_packet_truncates_human_turn_excerpts_before_notes() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_lead_turns(
            [
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "sess-1",
                    "turn_id": f"t{i}",
                    "ts": "2026-12-12T10:00:00+05:00",
                    "role": "user",
                    "repo_key": "org/repo",
                    "excerpt": "word " * 200,
                }
                for i in range(100)
            ]
        )
        events: list[dict[str, Any]] = []
        for kind in ("note", "friction"):
            for index in range(2):
                event_id = f"{kind}-{index}"
                events.append(
                    {
                        "host": "test-host",
                        "event_id": event_id,
                        "event": kind,
                        "ts": "2026-12-12T11:00:00+05:00",
                        "lead_session": "lead-pi",
                        "repo_key": "org/repo",
                        "text": f"{kind} {index}",
                        "raw": {"event_id": event_id, "text": f"{kind} {index}"},
                    }
                )
        for index in range(2):
            events.append(
                _ask(
                    f"anom-packet-{index}",
                    "2026-12-12T12:00:00+05:00",
                    final_outcome="ok",
                    ask_id=f"anom-packet-{index}",
                    raw={"autofix": 1, "check_exit": "0"},
                )
            )
        store.upsert_hd_events(events)
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=16384)
        assert packet["truncated_counts"]["human_turn_excerpts"] > 0
        assert len(packet["notes"]) == 2
        assert len(packet["friction"]) == 2
        assert packet["anomalies"]
    finally:
        store.close()


def test_signal_first_task_order_and_caps() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 10,
                    "title": "Clean early",
                    "state": "merged",
                    "merge_commit_sha": "merge10",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-11T09:00:00+05:00",
                    "merged_at": "2026-12-11T20:00:00+05:00",
                    "closed_at": "2026-12-11T20:00:00+05:00",
                },
                {
                    "repo_key": "org/repo",
                    "number": 13,
                    "title": "Reworked",
                    "state": "merged",
                    "merge_commit_sha": "merge13",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-13T09:00:00+05:00",
                    "merged_at": "2026-12-14T09:00:00+05:00",
                    "closed_at": "2026-12-14T09:00:00+05:00",
                },
                {
                    "repo_key": "org/repo",
                    "number": 14,
                    "title": "Closed",
                    "state": "closed",
                    "merge_commit_sha": "",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-15T09:00:00+05:00",
                    "closed_at": "2026-12-16T09:00:00+05:00",
                },
                {
                    "repo_key": "org/repo",
                    "number": 15,
                    "title": "Open",
                    "state": "open",
                    "merge_commit_sha": "",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-15T09:00:00+05:00",
                },
                {
                    "repo_key": "org/repo",
                    "number": 16,
                    "title": "Clean late",
                    "state": "merged",
                    "merge_commit_sha": "merge16",
                    "changed_files": [f"src/file{index}.py" for index in range(15)],
                    "closing_issues": [],
                    "created_at": "2026-12-18T09:00:00+05:00",
                    "merged_at": "2026-12-18T20:00:00+05:00",
                    "closed_at": "2026-12-18T20:00:00+05:00",
                },
            ]
        )
        store.upsert_git_commits(
            [
                {
                    "repo_key": "org/repo",
                    "sha": "fix13",
                    "ts": "2026-12-15T10:00:00+05:00",
                    "subject": "fix: handle null in app",
                    "changed_files": ["src/app.py"],
                }
            ]
        )
        asks: list[dict[str, Any]] = [
            dict(
                _ask(
                    f"in-window-{index}",
                    f"2026-12-18T10:{index:02d}:00+05:00",
                    final_outcome="ok",
                    ask_id=f"in-{index}",
                ),
                lead_session=f"lead-in-{index}",
            )
            for index in range(6)
        ]
        for index in range(6):
            asks.append(
                _ask(
                    f"old-{index}",
                    f"2026-12-13T10:{index:02d}:00+05:00",
                    final_outcome="ok",
                    ask_id=f"old-{index}",
                )
            )
        store.upsert_hd_events(asks)
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL)
        assert [str(task.get("pr_id")) for task in packet["tasks"]] == [
            "org/repo#13",
            "org/repo#14",
            "org/repo#15",
            "org/repo#16",
            "org/repo#10",
        ]
        by_pr = {str(task.get("pr_id")): task for task in packet["tasks"]}
        late = by_pr["org/repo#16"]
        assert late["outcome"] == "clean_merged"
        assert len(late["changed_files"]) == 10
        assert "in-window-0" in late["hd_event_ids"]
        assert "in-window-5" not in late["hd_event_ids"]
        assert len(late["hd_event_ids"]) == 5
        assert len(late["lead_session_ids"]) == 5
        assert late["hd_event_count"] == 6
        assert not any(f"old-{index}" in late["hd_event_ids"] for index in range(6))
    finally:
        store.close()


def test_spanning_lead_session_links_to_pr_without_asks() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 17,
                    "title": "Late PR",
                    "state": "merged",
                    "merge_commit_sha": "merge17",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-17T09:00:00+05:00",
                    "merged_at": "2026-12-17T20:00:00+05:00",
                    "closed_at": "2026-12-17T20:00:00+05:00",
                }
            ]
        )
        store.upsert_lead_sessions(
            [
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "spanning-lead",
                    "role": "lead",
                    "repo_key": "org/repo",
                    "cwd": "org/repo",
                    "started_at": "2026-12-10T09:00:00+05:00",
                    "ended_at": "2026-12-20T09:00:00+05:00",
                }
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL)
        task = next(item for item in packet["tasks"] if item.get("pr_id") == "org/repo#17")
        assert task["hd_event_ids"] == ["unknown"]
        assert task["lead_session_ids"] == ["spanning-lead"]
    finally:
        store.close()


def test_stale_branch_match_does_not_override_in_window_ask() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 17,
                    "title": "Late PR",
                    "state": "merged",
                    "merge_commit_sha": "merge17",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "head_ref": "work",
                    "created_at": "2026-12-17T09:00:00+05:00",
                    "merged_at": "2026-12-17T20:00:00+05:00",
                    "closed_at": "2026-12-17T20:00:00+05:00",
                }
            ]
        )
        store.upsert_hd_events(
            [
                dict(
                    _ask(
                        "stale-work-ask",
                        "2026-12-12T10:00:00+05:00",
                        final_outcome="ok",
                        ask_id="stale-work",
                    ),
                    branch="work",
                ),
                dict(
                    _ask(
                        "in-window-ask",
                        "2026-12-17T10:00:00+05:00",
                        final_outcome="ok",
                        ask_id="in-window",
                    ),
                    branch="",
                ),
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL)
        task = next(item for item in packet["tasks"] if item.get("pr_id") == "org/repo#17")
        assert task["hd_event_ids"] == ["in-window-ask"]
        assert task["hd_event_count"] == 1
        assert "stale-work-ask" not in task["hd_event_ids"]
    finally:
        store.close()


def test_two_phase_budget_preserves_high_signal_categories() -> None:
    store = RetroStore(":memory:")
    try:
        prs: list[dict[str, Any]] = []
        for index in range(120):
            day = 11 + index // 24
            hour = index % 24
            stamp = f"2026-12-{day:02d}T{hour:02d}:00:00+05:00"
            prs.append(
                {
                    "repo_key": "org/repo",
                    "number": 1000 + index,
                    "title": f"Clean {index}",
                    "state": "merged",
                    "merge_commit_sha": f"merge{index}",
                    "changed_files": [f"src/clean{index}.py"],
                    "closing_issues": [],
                    "created_at": stamp,
                    "merged_at": stamp,
                    "closed_at": stamp,
                }
            )
        commits: list[dict[str, Any]] = []
        for index in range(5):
            number = 201 + index
            stamp = f"2026-12-12T{9 + index:02d}:00:00+05:00"
            prs.append(
                {
                    "repo_key": "org/repo",
                    "number": number,
                    "title": f"Reworked {number}",
                    "state": "merged",
                    "merge_commit_sha": f"merge{number}",
                    "changed_files": [f"src/rework{number}.py"],
                    "closing_issues": [],
                    "created_at": stamp,
                    "merged_at": stamp,
                    "closed_at": stamp,
                }
            )
            commits.append(
                {
                    "repo_key": "org/repo",
                    "sha": f"fix{number}",
                    "ts": f"2026-12-12T{15 + index:02d}:00:00+05:00",
                    "subject": "fix: handle null in app",
                    "changed_files": [f"src/rework{number}.py"],
                }
            )
        for index in range(2):
            prs.append(
                {
                    "repo_key": "org/repo",
                    "number": 301 + index,
                    "title": f"Closed {index}",
                    "state": "closed",
                    "merge_commit_sha": "",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-16T09:00:00+05:00",
                    "closed_at": f"2026-12-16T{10 + index:02d}:00:00+05:00",
                }
            )
        store.upsert_gh_prs(prs)
        store.upsert_git_commits(commits)
        events: list[dict[str, Any]] = []
        for kind, count in (("note", 3), ("friction", 2)):
            for index in range(count):
                event_id = f"{kind}-{index}"
                events.append(
                    {
                        "host": "test-host",
                        "event_id": event_id,
                        "event": kind,
                        "ts": "2026-12-12T11:00:00+05:00",
                        "lead_session": "lead-pi",
                        "repo_key": "org/repo",
                        "text": f"{kind} {index}",
                        "raw": {"event_id": event_id, "text": f"{kind} {index}"},
                    }
                )
        for index in range(10):
            events.append(
                _ask(
                    f"anom-two-{index}",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id=f"anom-two-{index}",
                    raw={"autofix": 1},
                )
            )
        store.upsert_hd_events(events)
        store.upsert_lead_turns(
            [
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "sess-1",
                    "turn_id": f"t{i}",
                    "ts": "2026-12-12T10:00:00+05:00",
                    "role": "user",
                    "repo_key": "org/repo",
                    "excerpt": f"excerpt {i} " + "word " * 10,
                }
                for i in range(40)
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=32768)
        assert len(json.dumps(packet).encode("utf-8")) <= 32768
        outcomes = [str(task.get("outcome")) for task in packet["tasks"]]
        assert outcomes.count("implicit_rework") == 5
        assert outcomes.count("closed_unmerged") == 2
        assert len(packet["notes"]) == 3
        assert len(packet["friction"]) == 2
        assert len(packet["anomalies"]) == 10
        assert len(packet["implicit_rework_candidates"]) > 0
        assert packet["truncated_counts"]["tasks"] > 0
        assert packet["truncated_counts"]["human_turn_excerpts"] == 40 - len(
            packet["human_turn_excerpts"]
        )
    finally:
        store.close()


def test_two_phase_budget_cumulative_truncated_counts() -> None:
    store = RetroStore(":memory:")
    try:
        store.upsert_gh_prs(
            [
                {
                    "repo_key": "org/repo",
                    "number": 1000 + index,
                    "title": f"Clean {index}",
                    "state": "merged",
                    "merge_commit_sha": f"merge{index}",
                    "changed_files": ["src/app.py"],
                    "closing_issues": [],
                    "created_at": "2026-12-12T09:00:00+05:00",
                    "merged_at": "2026-12-12T10:00:00+05:00",
                    "closed_at": "2026-12-12T10:00:00+05:00",
                }
                for index in range(20)
            ]
        )
        store.upsert_lead_turns(
            [
                {
                    "host": "test-host",
                    "harness": "pi",
                    "session_id": "sess-1",
                    "turn_id": f"t{i}",
                    "ts": "2026-12-12T10:00:00+05:00",
                    "role": "user",
                    "repo_key": "org/repo",
                    "excerpt": f"{i:02d}" + "x" * 498,
                }
                for i in range(40)
            ]
        )
        store.upsert_hd_events(
            [
                _ask(
                    f"anom-trap-{index:04d}",
                    "2026-12-12T10:00:00+05:00",
                    final_outcome="ok",
                    ask_id=f"anom-trap-{index:04d}",
                    raw={"autofix": 1},
                )
                for index in range(30)
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        packet = metrics.build_packet(store, report, SINCE, UNTIL, max_bytes=16384)
        assert len(json.dumps(packet).encode("utf-8")) <= 16384
        assert len(packet["human_turn_excerpts"]) < 25
        assert packet["truncated_counts"]["human_turn_excerpts"] == 40 - len(
            packet["human_turn_excerpts"]
        )
    finally:
        store.close()


def test_collect_sync_remote_timeout_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import collect as collect_mod

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg"))
    captured: list[dict[str, Any]] = []

    def fake_remote(*args: Any, **kwargs: Any) -> dict[str, Any]:
        captured.append(dict(kwargs))
        return {"status": "ok", "host": "peer", "record_count": 0, "counts": {}}

    def fake_local(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return {"status": "ok", "counts": {}, "sources": {}}

    monkeypatch.setattr("collect.sync.sync_local", fake_local)
    monkeypatch.setattr("collect.sync.sync_remote", fake_remote)
    db_path = str(tmp_path / "collect.db")
    exit_code = collect_mod.main(
        [
            "sync",
            "--db",
            db_path,
            "--no-git",
            "--no-gh",
            "--remote-timeout",
            "90",
            "--remote",
            "peer=peer@example.invalid;collector.py",
        ]
    )
    assert exit_code == 0
    assert captured
    assert captured[-1].get("timeout") == 90.0

    exit_code = collect_mod.main(
        [
            "sync",
            "--db",
            db_path,
            "--no-git",
            "--no-gh",
            "--remote",
            "peer=peer@example.invalid;collector.py",
        ]
    )
    assert exit_code == 0
    assert "timeout" not in captured[-1]


def _review_row(
    review_key: str,
    *,
    branch: str,
    head: str,
    review_id: str = "",
    ts: str | None = None,
    repo_key: str = "org/repo",
) -> dict[str, Any]:
    return {
        "host": "test-host",
        "review_key": review_key,
        "review_id": review_id,
        "repo_key": repo_key,
        "branch": branch,
        "head": head,
        "model": "rev-model",
        "name": "review-a",
        "target": "review-a",
        "ts": ts,
    }


def test_loop_reviews_windowing_and_r2_rate() -> None:
    store = RetroStore(":memory:")
    try:
        ask_r2a = _ask("loop-r2a-ask", "2026-12-12T10:00:00+05:00", final_outcome="ok", ask_id="a1")
        ask_r2a.update(branch="feat/r2", review_id="r2a")
        ask_r2_fallback = _ask(
            "loop-r2-fallback-ask",
            "2026-12-12T11:00:00+05:00",
            final_outcome="ok",
            ask_id="a2",
        )
        ask_r2_fallback.update(branch="feat/r2", review_id="")
        ask_old = _ask(
            "loop-r-old-ask", "2026-12-01T10:00:00+05:00", final_outcome="ok", ask_id="a3"
        )
        ask_old.update(branch="feat/r2", review_id="r-old")
        ask_id_only = _ask(
            "loop-id-only-ask", "2026-12-12T13:00:00+05:00", final_outcome="ok", ask_id="a4"
        )
        ask_id_only.update(branch="", review_id="id-only")
        note_old = _ask(
            "loop-r-old-note-event", "2026-12-01T11:00:00+05:00", final_outcome="", ask_id="a5"
        )
        note_old.update(event="note", branch="feat/r2", review_id="r-old-note")
        store.upsert_hd_events([ask_r2a, ask_r2_fallback, ask_old, ask_id_only, note_old])
        store.upsert_hd_reviews(
            [
                _review_row(
                    "k-r1a",
                    branch="feat/r1",
                    head="aaa111",
                    review_id="rid-r1a",
                    ts="2026-12-12T10:00:00+05:00",
                ),
                _review_row(
                    "k-r1b",
                    branch="feat/r1",
                    head="aaa111",
                    review_id="rid-r1b",
                    ts="2026-12-12T12:00:00+05:00",
                ),
                _review_row("k-r2a", branch="feat/r2", head="bbb111", review_id="r2a"),
                _review_row("k-r2b", branch="feat/r2", head="bbb222", review_id="r2b"),
                _review_row("k-r-old", branch="feat/r2", head="bbb999", review_id="r-old"),
                _review_row(
                    "k-r-old-note", branch="feat/r2", head="bbb888", review_id="r-old-note"
                ),
                _review_row("k-id-only", branch="feat/id-only", head="ddd111", review_id="id-only"),
                _review_row(
                    "k-r2-dated-old",
                    branch="feat/r2",
                    head="bbb000",
                    review_id="rid-old",
                    ts="2026-12-01T10:00:00+05:00",
                ),
                _review_row("k-stale", branch="feat/stale", head="stale111", review_id="stale-1"),
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        reviews = report["loop"]["reviews"]
        assert reviews["total_reviews"] == 5
        assert reviews["reviewed_branches"] == 3
        assert reviews["r2_plus_branches"] == 1
        assert reviews["r2_rate"] == pytest.approx(1 / 3)
        assert reviews["rounds_per_branch"]["total"] == 4
        assert reviews["rounds_per_branch"]["median"] == pytest.approx(1.0)
    finally:
        store.close()


def test_loop_branches_wall_clock_and_role_counts() -> None:
    store = RetroStore(":memory:")
    try:
        one_worker = _ask(
            "loop-one-worker",
            "2026-12-12T10:02:00Z",
            final_outcome="ok",
            ask_id="b1",
            raw={
                "submit_ts": "2026-12-12T10:00:00Z",
                "gate_end_ts": "2026-12-12T10:05:00Z",
            },
        )
        one_worker.update(branch="feat/one", role="worker")
        one_sidekick = _ask(
            "loop-one-sidekick",
            "2026-12-12T10:07:00Z",
            final_outcome="ok",
            ask_id="b2",
            raw={
                "submit_ts": "2026-12-12T10:06:00Z",
                "gate_end_ts": "2026-12-12T10:08:00Z",
            },
        )
        one_sidekick.update(branch="feat/one", role="sidekick")
        two_first = _ask(
            "loop-two-first",
            "2026-12-12T11:02:00Z",
            final_outcome="ok",
            ask_id="b3",
            raw={"model_s": 60, "gates_s": 0},
        )
        two_first.update(branch="feat/two", role="worker")
        two_second = _ask(
            "loop-two-second",
            "2026-12-12T11:05:00Z",
            final_outcome="ok",
            ask_id="b4",
            raw={"model_s": 60, "gates_s": 0},
        )
        two_second.update(branch="feat/two", role="worker")
        unbranched = _ask(
            "loop-unbranched", "2026-12-12T12:00:00Z", final_outcome="ok", ask_id="b5"
        )
        unbranched.update(branch="", role="worker")
        store.upsert_hd_events([one_worker, one_sidekick, two_first, two_second, unbranched])
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        branches = report["loop"]["branches"]
        assert branches["branches_count"] == 2
        assert branches["unbranched_asks"] == 1
        assert branches["wall_clock_s"]["total_s"] == pytest.approx(720.0)
        assert branches["wall_clock_s"]["median_s"] == pytest.approx(360.0)
        assert branches["worker_asks_per_branch"]["total"] == 3
        assert branches["worker_asks_per_branch"]["median"] == pytest.approx(1.5)
        assert branches["sidekick_asks_per_branch"]["total"] == 1
        assert branches["branches_with_workers"] == 2
        assert branches["multi_worker_branches"] == 1
        assert branches["multi_worker_branch_rate"] == pytest.approx(0.5)
    finally:
        store.close()


def test_loop_metrics_compare_prev_deltas() -> None:
    store = RetroStore(":memory:")
    try:
        prev_ask = _ask(
            "loop-prev-ask",
            "2026-12-05T10:00:00Z",
            final_outcome="ok",
            ask_id="p1",
            raw={
                "submit_ts": "2026-12-05T10:00:00Z",
                "gate_end_ts": "2026-12-05T10:01:40Z",
                "model_s": 100,
            },
        )
        prev_ask.update(branch="feat/prev", role="worker")
        cur_first = _ask(
            "loop-cur-first",
            "2026-12-12T10:00:00Z",
            final_outcome="ok",
            ask_id="c1",
            raw={
                "submit_ts": "2026-12-12T10:00:00Z",
                "gate_end_ts": "2026-12-12T10:02:00Z",
            },
        )
        cur_first.update(branch="feat/cur", role="worker")
        cur_second = _ask(
            "loop-cur-second",
            "2026-12-12T10:03:00Z",
            final_outcome="ok",
            ask_id="c2",
            raw={
                "submit_ts": "2026-12-12T10:03:00Z",
                "gate_end_ts": "2026-12-12T10:04:10Z",
            },
        )
        cur_second.update(branch="feat/cur", role="worker")
        store.upsert_hd_events([prev_ask, cur_first, cur_second])
        store.upsert_hd_reviews(
            [
                _review_row(
                    "k-prev",
                    branch="feat/prev",
                    head="p111",
                    review_id="prev-rid",
                    ts="2026-12-05T12:00:00Z",
                ),
                _review_row(
                    "k-cur1",
                    branch="feat/cur",
                    head="c111",
                    review_id="cur-rid1",
                    ts="2026-12-12T12:00:00Z",
                ),
                _review_row(
                    "k-cur2",
                    branch="feat/cur",
                    head="c222",
                    review_id="cur-rid2",
                    ts="2026-12-13T12:00:00Z",
                ),
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF, compare_prev=True)
        assert report["deltas"]["review_r2_rate"] == pytest.approx(1.0)
        assert report["deltas"]["branch_wall_clock_median_s"] == pytest.approx(150.0)
        assert report["deltas"]["branch_worker_asks_median"] == pytest.approx(1.0)
    finally:
        store.close()
    reviews_only_store = RetroStore(":memory:")
    try:
        reviews_only_store.upsert_hd_reviews(
            [
                _review_row(
                    "k-prev-only",
                    branch="feat/prev-only",
                    head="p111",
                    review_id="prev-only-rid",
                    ts="2026-12-05T12:00:00Z",
                ),
                _review_row(
                    "k-cur-only1",
                    branch="feat/cur-only",
                    head="c111",
                    review_id="cur-only-rid1",
                    ts="2026-12-12T12:00:00Z",
                ),
                _review_row(
                    "k-cur-only2",
                    branch="feat/cur-only",
                    head="c222",
                    review_id="cur-only-rid2",
                    ts="2026-12-13T12:00:00Z",
                ),
            ]
        )
        reviews_only_report = metrics.compute_report(
            reviews_only_store, SINCE, UNTIL, as_of=AS_OF, compare_prev=True
        )
        assert reviews_only_report["prev_window_coverage"] != "missing"
        assert reviews_only_report["deltas"]["review_r2_rate"] == pytest.approx(1.0)
    finally:
        reviews_only_store.close()


def test_loop_metrics_render_markdown_and_empty_tolerance() -> None:
    store = RetroStore(":memory:")
    try:
        ask = _ask(
            "loop-render-ask",
            "2026-12-12T10:00:00Z",
            final_outcome="ok",
            ask_id="m1",
            raw={
                "submit_ts": "2026-12-12T10:00:00Z",
                "gate_end_ts": "2026-12-12T10:05:00Z",
            },
        )
        ask.update(branch="feat/render", role="worker")
        store.upsert_hd_events([ask])
        store.upsert_hd_reviews(
            [
                _review_row(
                    "k-render1",
                    branch="feat/render",
                    head="h111",
                    review_id="render-rid1",
                    ts="2026-12-12T12:00:00Z",
                ),
                _review_row(
                    "k-render2",
                    branch="feat/render",
                    head="h222",
                    review_id="render-rid2",
                    ts="2026-12-13T12:00:00Z",
                ),
            ]
        )
        report = metrics.compute_report(store, SINCE, UNTIL, as_of=AS_OF)
        markdown = metrics.render_markdown(report)
        assert "## Loop Efficiency" in markdown
        assert "R2+ branches" in markdown
        assert "branch wall_clock_s median/p90" in markdown
        assert "R2 rate 1" in markdown
        assert "300/300" in markdown
        assert "1/1" in markdown
        assert "0/0" in markdown
    finally:
        store.close()
    empty_store = RetroStore(":memory:")
    try:
        empty_report = metrics.compute_report(empty_store, SINCE, UNTIL, as_of=AS_OF)
        assert empty_report["loop"]["reviews"]["r2_rate"] is None
        assert empty_report["loop"]["branches"]["multi_worker_branch_rate"] is None
        assert empty_report["loop"]["reviews"]["rounds_per_branch"]["median"] is None
        assert empty_report["loop"]["branches"]["wall_clock_s"]["median_s"] is None
    finally:
        empty_store.close()
    legacy_markdown = metrics.render_markdown({})
    assert "## Loop Efficiency" in legacy_markdown
