from __future__ import annotations

import io
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from retrolib import adapters, schema, sync
from retrolib import store as store_mod

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


@pytest.fixture(autouse=True)
def _isolate_xdg_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg-config"))


def _write_jsonl(path: Path, lines: list[Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    rendered: list[str] = []
    for line in lines:
        if isinstance(line, str):
            rendered.append(line)
        else:
            rendered.append(json.dumps(line, ensure_ascii=False))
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
    session_id: str,
    cwd: str,
    started: str,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    return [
        {"type": "session", "id": session_id, "timestamp": started, "cwd": cwd},
        *messages,
    ]


def _cfg(tmp_path: Path, **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "host": "test-host",
        "paths": {
            "hd_cache": str(tmp_path / "hd-cache"),
            "pi_sessions": str(tmp_path / "pi-sessions"),
            "agy_dir": str(tmp_path / "agy"),
            "codex_dir": str(tmp_path / "codex"),
            "opencode_db": str(tmp_path / "opencode" / "opencode.db"),
            "retro_log": str(tmp_path / "llstack" / "retro-log.jsonl"),
        },
    }
    paths_over = overrides.pop("paths", None)
    base.update(overrides)
    if isinstance(paths_over, dict):
        merged_paths = dict(base["paths"])
        merged_paths.update(paths_over)
        base["paths"] = merged_paths
    return sync.load_config(None, base)


def _open_store(tmp_path: Path, name: str = "retro.db") -> store_mod.RetroStore:
    return store_mod.RetroStore(tmp_path / name)


def _query(
    store_obj: store_mod.RetroStore, sql: str, params: tuple[Any, ...] = ()
) -> list[tuple[Any, ...]]:
    return list(store_obj.conn.execute(sql, params).fetchall())


def test_r1_duplicate_v1_redaction_and_excerpt_bound(tmp_path: Path) -> None:
    hd_cache = tmp_path / "hd-cache"
    repo = tmp_path / "repo"
    friction_line = json.dumps(
        {
            "event": "friction",
            "ts": "2026-01-01T00:00:00+0000",
            "project": str(repo),
            "text": "same friction",
        }
    )
    ask = {
        "v": 2,
        "event_id": "ask-1",
        "event": "ask",
        "ts": "2026-01-01T01:00:00+0000",
        "project": str(repo),
        "model": "m1",
        "check": "token=canaryCheckSecret run",
        "fallback_errors": ["Bearer canaryFallbackSecret"],
        "reasons": ["password=canaryReasonSecret"],
        "note": {"text": "sk-canary12345678"},
        "text": "token=canaryCheckSecret",
        "attempts": [],
    }
    _write_jsonl(hd_cache / "journal.jsonl", [friction_line, friction_line, ask])
    pi_file = tmp_path / "pi-sessions" / "proj" / "2026-01-01T00-00-00_uuid-long.jsonl"
    long_text = "x" * 600
    _write_jsonl(
        pi_file,
        _pi_session_rows(
            "sess-long",
            str(repo),
            "2026-01-01T00:00:00Z",
            [
                _pi_message("u1", "2026-01-01T00:01:00Z", "user", long_text),
                _pi_message("a1", "2026-01-01T00:02:00Z", "assistant", "ok", model="m1"),
            ],
        ),
    )
    cfg = _cfg(tmp_path)
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, cfg, "2025-12-01T00:00:00+00:00")
        first = _query(store_obj, "SELECT COUNT(*) FROM hd_events WHERE event='friction'")[0][0]
        sync.sync_local(store_obj, cfg, "2025-12-01T00:00:00+00:00")
        second = _query(store_obj, "SELECT COUNT(*) FROM hd_events WHERE event='friction'")[0][0]
        assert first == 2
        assert second == 2
        assert _query(store_obj, "SELECT COUNT(*) FROM hd_events")[0][0] == 3
        raw_values = [
            str(value)
            for row in store_obj.fetch_all("hd_events")
            for value in row.values()
            if value is not None
        ]
        joined = "\n".join(raw_values)
        for canary in (
            "canaryCheckSecret",
            "canaryFallbackSecret",
            "canaryReasonSecret",
            "sk-canary12345678",
        ):
            assert canary not in joined
        excerpts = _query(store_obj, "SELECT excerpt FROM lead_turns WHERE session_id='sess-long'")
        assert excerpts
        assert len(str(excerpts[0][0])) <= 500
        for suffix in ("", "-wal"):
            blob_path = Path(str(tmp_path / "retro.db") + suffix)
            if blob_path.is_file():
                blob = blob_path.read_bytes().decode("utf-8", "replace")
                for canary in ("canaryCheckSecret", "canaryFallbackSecret", "canaryReasonSecret"):
                    assert canary not in blob
    finally:
        store_obj.close()


def test_r2a_partial_overlap_precedence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    session_uuid = "11111111-2222-3333-4444-555555555555"
    hd_cache = tmp_path / "hd-cache"
    ask = {
        "v": 2,
        "event_id": "ask-overlap",
        "event": "ask",
        "ts": "2026-01-01T01:00:00+00:00",
        "project": str(repo),
        "model": "m1",
        "attempts": [
            {
                "usage_entries": [
                    {
                        "session_uuid": session_uuid,
                        "entry_id": "e1",
                        "ts": "2026-01-01T00:01:00Z",
                        "model": "m1",
                        "usage": {"input": 11, "output": 1},
                    }
                ]
            }
        ],
    }
    _write_jsonl(hd_cache / "journal.jsonl", [ask])
    hd_pi_file = hd_cache / "sessions" / "s_lead" / "pi-sessions" / "worker.jsonl"
    _write_jsonl(
        hd_pi_file,
        _pi_session_rows(
            session_uuid,
            str(repo),
            "2026-01-01T00:00:00Z",
            [
                _pi_message("e1", "2026-01-01T00:01:00Z", "assistant", "a", model="m1"),
                _pi_message("e2", "2026-01-01T00:02:00Z", "assistant", "b", model="m1"),
            ],
        ),
    )
    pi_file = tmp_path / "pi-sessions" / "proj" / f"2026-01-01T00-00-00_{session_uuid}.jsonl"
    _write_jsonl(
        pi_file,
        _pi_session_rows(
            session_uuid,
            str(repo),
            "2026-01-01T00:00:00Z",
            [
                _pi_message("e1", "2026-01-01T00:01:00Z", "assistant", "a", model="m1"),
                _pi_message("e2", "2026-01-01T00:02:00Z", "assistant", "b", model="m1"),
                _pi_message("e3", "2026-01-01T00:03:00Z", "assistant", "c", model="m1"),
            ],
        ),
    )
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, _cfg(tmp_path), "2025-12-01T00:00:00+00:00")
        rows = _query(
            store_obj,
            "SELECT entry_id, source FROM usage_entries WHERE session_id=? ORDER BY entry_id",
            (session_uuid,),
        )
        assert rows == [
            ("e1", "hd_journal"),
            ("e2", "hd_pi_session"),
            ("e3", "pi_session"),
        ]
    finally:
        store_obj.close()


def test_r2b_brief_first_and_r2c_manual_tmp(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    brief_file = tmp_path / "pi-sessions" / "a" / "brief.jsonl"
    _write_jsonl(
        brief_file,
        _pi_session_rows(
            "brief-sess",
            str(repo),
            "2026-01-01T00:00:00Z",
            [
                _pi_message(
                    "u1",
                    "2026-01-01T00:01:00Z",
                    "user",
                    "Goal: ship it\nContext: details\nOUTPUT_FILE: out.md",
                ),
                _pi_message("a1", "2026-01-01T00:02:00Z", "assistant", "done", model="m1"),
            ],
        ),
    )
    manual_file = tmp_path / "pi-sessions" / "b" / "manual.jsonl"
    _write_jsonl(
        manual_file,
        _pi_session_rows(
            "manual-sess",
            str(tmp_path / "manual"),
            "2026-01-01T00:00:00Z",
            [
                _pi_message("u1", "2026-01-01T00:01:00Z", "user", "hello real prompt"),
                _pi_message("a1", "2026-01-01T00:02:00Z", "assistant", "hi", model="m1"),
            ],
        ),
    )
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, _cfg(tmp_path), "2025-12-01T00:00:00+00:00")
        roles = dict(_query(store_obj, "SELECT session_id, role FROM lead_sessions"))
        assert roles.get("brief-sess") == "hd_worker"
        assert roles.get("manual-sess") == "lead"
        usage_roles = dict(
            _query(
                store_obj,
                "SELECT session_id, role || ':' || source FROM usage_entries",
            )
        )
        assert usage_roles.get("brief-sess") == "hd_worker:pi_session"
    finally:
        store_obj.close()


def test_r1_human_worktree_session_is_lead_not_hd_worker(tmp_path: Path) -> None:
    worktree_cwd = "/home/u/.herdr/worktrees/repo/w1"
    ordinary = [
        _pi_message("u1", "2026-01-01T00:01:00Z", "user", "hello real prompt"),
        _pi_message("a1", "2026-01-01T00:02:00Z", "assistant", "hi", model="m1"),
    ]
    brief = [
        _pi_message(
            "u1",
            "2026-01-01T00:01:00Z",
            "user",
            "Goal: ship it\nContext: details\nOUTPUT_FILE: out.md",
        ),
        _pi_message("a1", "2026-01-01T00:02:00Z", "assistant", "done", model="m1"),
    ]
    cases = [
        ("human-sess", worktree_cwd, ordinary),
        ("human-wt-sess", "/home/u/repos/-wt-/repo", ordinary),
        ("human-trailing-sess", "/home/u/repo/worktrees", ordinary),
        ("known-sess", worktree_cwd, ordinary),
        ("brief-sess", worktree_cwd, brief),
    ]
    pi_root = tmp_path / "pi-sessions"
    for session_id, cwd, messages in cases:
        _write_jsonl(
            pi_root / "proj" / f"{session_id}.jsonl",
            _pi_session_rows(session_id, cwd, "2026-01-01T00:00:00Z", messages),
        )
    parsed = adapters.parse_pi(pi_root, host="test-host", hd_session_ids={"known-sess"})
    session_roles = {row["session_id"]: row["role"] for row in parsed["lead_sessions"]}
    usage_roles = {row["session_id"]: row["role"] for row in parsed["usage_entries"]}
    assert session_roles == {
        "human-sess": "lead",
        "human-wt-sess": "lead",
        "human-trailing-sess": "lead",
        "known-sess": "hd_worker",
        "brief-sess": "hd_worker",
    }
    assert usage_roles == session_roles


def test_r1_stale_worktree_hd_worker_becomes_lead_on_resync(tmp_path: Path) -> None:
    worktree_cwd = "/home/u/.herdr/worktrees/repo/w1"
    cases = [
        ("stale-sess", worktree_cwd, None, "lead"),
        ("plain-sess", "/work/org/repo", None, "hd_worker"),
        ("hdpi-sess", worktree_cwd, "hd_pi_session", "hd_worker"),
        ("hdjournal-sess", worktree_cwd, "hd_journal", "hd_worker"),
    ]
    pi_root = tmp_path / "pi-sessions"
    for session_id, cwd, _persisted, _expected in cases:
        _write_jsonl(
            pi_root / f"{session_id}.jsonl",
            _pi_session_rows(
                session_id,
                cwd,
                "2026-01-01T00:00:00Z",
                [
                    _pi_message("u1", "2026-01-01T00:01:00Z", "user", "hello real prompt"),
                    _pi_message("e1", "2026-01-01T00:02:00Z", "assistant", "hi", model="m1"),
                    _pi_message("e2", "2026-01-01T00:03:00Z", "assistant", "again", model="m1"),
                ],
            ),
        )
    store_obj = _open_store(tmp_path)
    try:
        session_base = {"host": "test-host", "harness": "pi", "role": "hd_worker"}
        usage_base = {**session_base, "source": "pi_session"}
        for session_id, cwd, persisted, _expected in cases:
            store_obj.upsert_lead_sessions([{**session_base, "session_id": session_id, "cwd": cwd}])
            rows = [{**usage_base, "session_id": session_id, "entry_id": "e1"}]
            if persisted:
                rows.append(
                    {**usage_base, "session_id": session_id, "entry_id": "e0", "source": persisted}
                )
            store_obj.upsert_usage_entries(rows)
        store_obj.upsert_usage_entries(
            [
                {
                    **usage_base,
                    "host": "other-host",
                    "session_id": "stale-sess",
                    "entry_id": "x1",
                    "source": "hd_journal",
                }
            ]
        )
        fresh = adapters.parse_pi(pi_root, host="test-host")
        assert {row["session_id"]: row["role"] for row in fresh["lead_sessions"]} == {
            case[0]: "lead" for case in cases
        }
        sync.sync_local(store_obj, _cfg(tmp_path), "2025-12-01T00:00:00+00:00")
        assert dict(
            _query(store_obj, "SELECT session_id, role FROM lead_sessions WHERE host='test-host'")
        ) == {case[0]: case[3] for case in cases}
        expected_usage = [
            (sid, entry, source, expected if source == "pi_session" else "hd_worker")
            for sid, _cwd, persisted, expected in cases
            for entry, source in (
                [("e0", persisted), ("e1", "pi_session"), ("e2", "pi_session")]
                if persisted
                else [("e1", "pi_session"), ("e2", "pi_session")]
            )
        ]
        assert _query(
            store_obj,
            "SELECT session_id, entry_id, source, role FROM usage_entries "
            "WHERE host='test-host' ORDER BY session_id, entry_id",
        ) == sorted(expected_usage)
        assert _query(
            store_obj,
            "SELECT session_id, entry_id, role FROM usage_entries WHERE host='other-host'",
        ) == [("stale-sess", "x1", "hd_worker")]
    finally:
        store_obj.close()


def test_r2d_week_boundary_gate_feedback_and_models(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    pi_file = tmp_path / "pi-sessions" / "a" / "week.jsonl"
    _write_jsonl(
        pi_file,
        _pi_session_rows(
            "week-sess",
            str(repo),
            "2026-01-04T09:00:00Z",
            [
                _pi_message("u1", "2026-01-04T09:01:00Z", "user", "first question"),
                _pi_message("a1", "2026-01-04T09:02:00Z", "assistant", "one", model="m1"),
                _pi_message("g1", "2026-01-04T09:03:00Z", "user", "hd checked your turn: redo"),
                _pi_message("u2", "2026-01-06T09:01:00Z", "user", "second question"),
                _pi_message("a2", "2026-01-06T09:02:00Z", "assistant", "two", model="m2"),
            ],
        ),
    )
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, _cfg(tmp_path), "2025-12-01T00:00:00+00:00")
        human = _query(
            store_obj, "SELECT human_turns FROM lead_sessions WHERE session_id='week-sess'"
        )
        assert human == [(2,)]
        models = [
            row[0]
            for row in _query(
                store_obj,
                "SELECT model FROM usage_entries WHERE session_id='week-sess' ORDER BY ts",
            )
        ]
        assert models == ["m1", "m2"]
        split = _query(
            store_obj,
            "SELECT entry_id, model FROM usage_entries "
            "WHERE session_id='week-sess' AND ts >= '2026-01-05T00:00:00.000000Z'",
        )
        assert split == [("a2", "m2")]
        gate = _query(
            store_obj,
            "SELECT is_gate_feedback FROM lead_turns WHERE session_id='week-sess' AND turn_id='g1'",
        )
        assert gate == [(1,)]
    finally:
        store_obj.close()


def _snapshot_state(path: Path) -> dict[str, tuple[int, int]]:
    state: dict[str, tuple[int, int]] = {}
    for candidate in sorted(path.parent.glob(path.name + "*")):
        if candidate.is_file():
            stat = candidate.stat()
            state[candidate.name] = (stat.st_size, stat.st_mtime_ns)
    return state


def test_r2e_live_wal_agy_opencode_uncommitted_invisible(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    agy_dir = tmp_path / "agy"
    agy_dir.mkdir(parents=True, exist_ok=True)
    agy_db = agy_dir / "conversation_summaries.db"
    agy_setup = sqlite3.connect(str(agy_db))
    agy_setup.execute("PRAGMA journal_mode=WAL")
    agy_setup.execute("PRAGMA wal_autocheckpoint=0")
    agy_setup.execute(
        "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, "
        "nesting_depth INTEGER, workspace_uris TEXT, last_modified_time TEXT)"
    )
    agy_setup.execute(
        "INSERT INTO conversation_summaries VALUES (?, 0, ?, ?)",
        ("cid-a", json.dumps([f"file://{repo}"]), "2026-01-01T00:00:00Z"),
    )
    agy_setup.execute(
        "INSERT INTO conversation_summaries VALUES (?, 2, ?, ?)",
        ("cid-nested", json.dumps([f"file://{repo}"]), "2026-01-01T00:00:00Z"),
    )
    agy_setup.commit()
    transcript = (
        agy_dir / "brain" / "cid-a" / ".system_generated" / "logs" / "transcript_full.jsonl"
    )
    _write_jsonl(
        transcript,
        [
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-01-01T00:01:00Z",
                "content": (
                    "<USER_REQUEST>\nreal agy prompt\n</USER_REQUEST>\n"
                    "<ADDITIONAL_METADATA>\ntoken=canaryMetaSecret\n</ADDITIONAL_METADATA>\n"
                    "<USER_SETTINGS_CHANGE>\nchanged\n</USER_SETTINGS_CHANGE>"
                ),
            },
            {
                "step_index": 1,
                "source": "PLANNER_RESPONSE",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-01-01T00:02:00Z",
                "content": "answer",
                "usage": {"input": 20, "output": 3},
            },
            {
                "step_index": 2,
                "source": "SYSTEM",
                "type": "CHECKPOINT",
                "created_at": "2026-01-01T00:03:00Z",
                "content": "compact",
            },
        ],
    )
    oc_dir = tmp_path / "opencode"
    oc_dir.mkdir(parents=True, exist_ok=True)
    oc_db = oc_dir / "opencode.db"
    oc_setup = sqlite3.connect(str(oc_db))
    oc_setup.execute("PRAGMA journal_mode=WAL")
    oc_setup.execute("PRAGMA wal_autocheckpoint=0")
    oc_setup.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, "
        "time_created INTEGER, time_updated INTEGER)"
    )
    oc_setup.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, "
        "time_created INTEGER, data TEXT)"
    )
    oc_setup.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT)"
    )
    oc_setup.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?)",
        ("ses-1", str(repo), 1767225600000, 1767225800000),
    )
    oc_setup.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?)",
        (
            "msg-u1",
            "ses-1",
            1767225601000,
            json.dumps({"role": "user", "time": {"created": 1767225601000}}),
        ),
    )
    oc_setup.execute(
        "INSERT INTO part VALUES (?, ?, ?, ?)",
        ("prt-1", "msg-u1", "ses-1", json.dumps({"type": "text", "text": "opencode prompt"})),
    )
    oc_setup.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?)",
        (
            "msg-a1",
            "ses-1",
            1767225610000,
            json.dumps(
                {
                    "role": "assistant",
                    "modelID": "oc-model",
                    "cost": 0.25,
                    "tokens": {"input": 30, "output": 4, "cache": {"read": 2, "write": 0}},
                }
            ),
        ),
    )
    oc_setup.commit()

    agy_writer = sqlite3.connect(str(agy_db))
    agy_writer.execute("PRAGMA wal_autocheckpoint=0")
    agy_writer.execute("BEGIN IMMEDIATE")
    agy_writer.execute(
        "INSERT INTO conversation_summaries VALUES ('cid-ghost', 0, '[]', '2026-01-01T00:00:00Z')"
    )
    oc_writer = sqlite3.connect(str(oc_db))
    oc_writer.execute("PRAGMA wal_autocheckpoint=0")
    oc_writer.execute("BEGIN IMMEDIATE")
    oc_writer.execute(
        "INSERT INTO session VALUES ('ses-ghost', ?, 1767225600000, 1767225800000)", (str(repo),)
    )
    agy_before = _snapshot_state(agy_db)
    oc_before = _snapshot_state(oc_db)
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, _cfg(tmp_path), "2025-12-01T00:00:00+00:00")
        session_ids = {row[0] for row in _query(store_obj, "SELECT session_id FROM lead_sessions")}
        assert "cid-a" in session_ids
        assert "cid-nested" in session_ids
        assert "ses-1" in session_ids
        assert "cid-ghost" not in session_ids
        assert "ses-ghost" not in session_ids
        roles = dict(_query(store_obj, "SELECT session_id, role FROM lead_sessions"))
        assert roles.get("cid-a") == "lead"
        assert roles.get("cid-nested") == "nested"
        agy_usage = _query(
            store_obj,
            "SELECT cost_usd, priced FROM usage_entries WHERE source='agy' AND session_id='cid-a'",
        )
        assert agy_usage == [(None, 0)]
        excerpts = [
            str(row[0])
            for row in _query(store_obj, "SELECT excerpt FROM lead_turns WHERE session_id='cid-a'")
        ]
        assert excerpts == ["real agy prompt"]
        assert "canaryMetaSecret" not in "\n".join(excerpts)
        assert _snapshot_state(agy_db) == agy_before
        assert _snapshot_state(oc_db) == oc_before
    finally:
        store_obj.close()
        agy_writer.rollback()
        oc_writer.rollback()
        agy_writer.close()
        oc_writer.close()
        agy_setup.close()
        oc_setup.close()


def test_r2f_codex_smoke_and_lead(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    codex_dir = tmp_path / "codex" / "2026" / "01" / "01"
    smoke_id = "aaaaaaaa-1111-2222-3333-444444444444"
    lead_id = "bbbbbbbb-1111-2222-3333-444444444444"
    _write_jsonl(
        codex_dir / f"rollout-2026-01-01T00-00-00-{smoke_id}.jsonl",
        [
            {
                "timestamp": "2026-01-01T00:00:00Z",
                "type": "session_meta",
                "payload": {"session_id": smoke_id, "cwd": str(repo)},
            },
            {
                "timestamp": "2026-01-01T00:01:00Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "msg-u-smoke",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "only prompt"}],
                },
            },
        ],
    )
    _write_jsonl(
        codex_dir / f"rollout-2026-01-01T00-05-00-{lead_id}.jsonl",
        [
            {
                "timestamp": "2026-01-01T00:05:00Z",
                "type": "session_meta",
                "payload": {"session_id": lead_id, "cwd": str(repo)},
            },
            {
                "timestamp": "2026-01-01T00:05:10Z",
                "type": "turn_context",
                "payload": {"model": "codex-model"},
            },
            {
                "timestamp": "2026-01-01T00:05:20Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "msg-u-lead",
                    "role": "user",
                    "content": [{"type": "input_text", "text": "one question"}],
                },
            },
            {
                "timestamp": "2026-01-01T00:05:30Z",
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "id": "msg-a-lead",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "one answer"}],
                },
            },
            {
                "timestamp": "2026-01-01T00:05:31Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {
                            "input_tokens": 40,
                            "output_tokens": 2,
                            "cached_input_tokens": 0,
                        }
                    },
                },
            },
        ],
    )
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, _cfg(tmp_path), "2025-12-01T00:00:00+00:00")
        roles = dict(_query(store_obj, "SELECT session_id, role FROM lead_sessions"))
        assert roles.get(smoke_id) == "smoke"
        assert roles.get(lead_id) == "lead"
        tool_calls = _query(
            store_obj, "SELECT tool_calls FROM lead_sessions WHERE session_id=?", (lead_id,)
        )
        assert tool_calls == [(0,)]
        assert _query(
            store_obj, "SELECT COUNT(*) FROM usage_entries WHERE session_id=?", (smoke_id,)
        ) == [(0,)]
    finally:
        store_obj.close()


def test_r2g_and_r3_excluded_repo_undated_and_retro_log(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    hd_cache = tmp_path / "hd-cache"
    _write_jsonl(
        hd_cache / "journal.jsonl",
        [
            {
                "event": "friction",
                "ts": "2026-01-09T00:00:00+0000",
                "project": str(repo),
                "text": "public friction",
            },
            {
                "event": "friction",
                "ts": "2026-01-09T00:00:01+0000",
                "project": "org/priv",
                "text": "private ordinary words",
            },
        ],
    )
    _write_jsonl(
        hd_cache / "reviews.jsonl",
        [
            {
                "id": "r1",
                "rd": str(tmp_path / "run"),
                "root": str(repo),
                "branch": "main",
                "head": "abc123",
                "model": "rev-model",
                "name": "reviewer",
                "target": "reviewer",
            }
        ],
    )
    _write_jsonl(
        tmp_path / "llstack" / "retro-log.jsonl",
        [
            {
                "date": "2025-12-31T00:00:00+00:00",
                "repo": "org/repo",
                "models": ["m1"],
                "applied": [{"what": "kept item"}],
            }
        ],
    )
    pi_file = tmp_path / "pi-sessions" / "a" / "priv.jsonl"
    _write_jsonl(
        pi_file,
        _pi_session_rows(
            "priv-sess",
            "org/priv",
            "2026-01-09T00:00:00Z",
            [
                _pi_message("u1", "2026-01-09T00:01:00Z", "user", "private ordinary words"),
                _pi_message("a1", "2026-01-09T00:02:00Z", "assistant", "secret reply", model="m1"),
            ],
        ),
    )
    cfg = _cfg(tmp_path, exclude_repos=["org/priv"])
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, cfg, "2026-01-03T00:00:00+00:00")
        reviews = _query(store_obj, "SELECT review_id, ts FROM hd_reviews")
        assert reviews == [("r1", None)]
        retro_rows = _query(store_obj, "SELECT ts, date FROM retro_log_entries")
        assert retro_rows == [("2025-12-31T00:00:00.000000Z", "2025-12-31T00:00:00.000000Z")]
        assert _query(store_obj, "SELECT COUNT(*) FROM hd_events WHERE text LIKE '%private%'") == [
            (0,)
        ]
        assert _query(
            store_obj, "SELECT COUNT(*) FROM lead_sessions WHERE session_id='priv-sess'"
        ) == [(0,)]
        assert _query(
            store_obj, "SELECT COUNT(*) FROM lead_turns WHERE excerpt LIKE '%private%'"
        ) == [(0,)]
        assert _query(
            store_obj, "SELECT COUNT(*) FROM usage_entries WHERE session_id='priv-sess'"
        ) == [(0,)]
        hd_source = _query(
            store_obj, "SELECT status FROM sources WHERE host='test-host' AND source='hd'"
        )
        assert hd_source == [("ok",)]
    finally:
        store_obj.close()


def test_r4_export_bundle_redacted_filtered_and_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _open_store(tmp_path, "source.db")
    try:
        source.upsert_hd_events(
            {
                "host": "test-host",
                "event_id": "ev-pub",
                "event": "ask",
                "ts": "2026-01-02T00:00:00+00:00",
                "repo_key": "org/pub",
                "text": "token=canaryExportSecret",
                "raw": {
                    "event": "ask",
                    "check": "Bearer canaryExportSecret",
                    "repo_key": "org/pub",
                },
            }
        )
        source.upsert_hd_events(
            {
                "host": "test-host",
                "event_id": "ev-priv",
                "event": "note",
                "ts": "2026-01-02T00:00:00+00:00",
                "repo_key": "org/priv",
                "text": "private export words",
                "raw": {"event": "note", "text": "private export words"},
            }
        )
        source.upsert_hd_reviews(
            {
                "host": "test-host",
                "review_key": "r-export",
                "review_id": "r-export",
                "repo_key": "org/pub",
                "branch": "main",
                "head": "def456",
                "raw": {"id": "r-export", "root": "org/pub"},
            }
        )
        source.upsert_retro_log_entries(
            {
                "host": "test-host",
                "entry_key": "retro-export",
                "repo_key": "org/pub",
                "ts": "2025-12-20T00:00:00+00:00",
                "date": "2025-12-20T00:00:00+00:00",
                "applied": [{"what": "kept"}],
                "raw": {"date": "2025-12-20T00:00:00+00:00", "repo": "org/pub"},
            }
        )
        source.upsert_usage_entries(
            {
                "host": "test-host",
                "session_id": "sess-export",
                "entry_id": "e1",
                "source": "pi_session",
                "harness": "pi",
                "role": "lead",
                "repo_key": "org/pub",
                "ts": "2026-01-02T00:00:00+00:00",
                "model": "m1",
                "input_tokens": 3,
            }
        )
        source.upsert_lead_sessions(
            {
                "host": "test-host",
                "harness": "pi",
                "session_id": "sess-export",
                "role": "lead",
                "repo_key": "org/pub",
                "started_at": "2026-01-02T00:00:00+00:00",
                "models": ["m1"],
            }
        )
        source.upsert_lead_turns(
            {
                "host": "test-host",
                "harness": "pi",
                "session_id": "sess-export",
                "turn_id": "u1",
                "ts": "2026-01-02T00:00:00+00:00",
                "role": "user",
                "repo_key": "org/pub",
                "excerpt": "export prompt",
            }
        )
        cfg = sync.load_config(
            None,
            {
                "host": "test-host",
                "exclude_repos": ["org/priv"],
                "db_path": str(tmp_path / "source.db"),
            },
        )
        exported_count = sync.export_bundle(cfg, "2026-01-01T00:00:00+00:00", "test-host")
        output = capsys.readouterr().out
    finally:
        source.close()
    lines = [line for line in output.splitlines() if line.strip()]
    parsed = [json.loads(line) for line in lines]
    assert "canaryExportSecret" not in output
    assert "org/priv" not in output
    assert "private export words" not in output
    assert parsed[-1]["record_type"] == "bundle_end"
    assert parsed[-1]["record_count"] == len(parsed) - 1
    assert int(exported_count) == len(parsed) - 1
    record_types = {str(item.get("record_type")) for item in parsed[:-1]}
    assert "hd_reviews" in record_types
    assert "retro_log_entries" in record_types

    dest = _open_store(tmp_path, "dest.db")
    bundle_text = output

    def runner(cmd: list[str], timeout: float = 30.0) -> Any:
        assert cmd[:2] == ["ssh", "-o"]
        return subprocess.CompletedProcess(cmd, 0, stdout=bundle_text, stderr="")

    try:
        result = sync.sync_remote(
            dest,
            {"name": "test-host", "ssh": "peer@example.invalid", "collector_cmd": "collector.py"},
            "2026-01-01T00:00:00+00:00",
            config=cfg,
            runner=runner,
        )
        assert result["status"] == "ok"
        assert _query(dest, "SELECT COUNT(*) FROM hd_events") == [(1,)]
        assert _query(dest, "SELECT COUNT(*) FROM hd_reviews") == [(1,)]
        assert _query(dest, "SELECT COUNT(*) FROM retro_log_entries") == [(1,)]
        assert _query(dest, "SELECT COUNT(*) FROM usage_entries") == [(1,)]
    finally:
        dest.close()


def test_r5_remote_failures_are_atomic(tmp_path: Path) -> None:
    dest = _open_store(tmp_path, "remote.db")
    remote = {
        "name": "peer-a",
        "ssh": "peer@example.invalid",
        "collector_cmd": "collector.py",
    }
    good_line = json.dumps(
        {
            "record_type": "usage_entries",
            "host": "peer-a",
            "session_id": "sess-peer",
            "entry_id": "e1",
            "source": "pi_session",
            "harness": "pi",
            "role": "lead",
            "repo_key": "org/pub",
            "ts": "2026-01-02T00:00:00+00:00",
            "model": "orig-model",
            "input_tokens": 7,
        }
    )
    trailer = json.dumps({"record_type": "bundle_end", "host": "peer-a", "record_count": 1})
    good_bundle = good_line + "\n" + trailer + "\n"

    def ok_runner(cmd: list[str], timeout: float = 30.0) -> Any:
        return subprocess.CompletedProcess(cmd, 0, stdout=good_bundle, stderr="")

    try:
        first = sync.sync_remote(dest, remote, "2026-01-01T00:00:00+00:00", runner=ok_runner)
        assert first["status"] == "ok"
        before_row = dest.conn.execute(
            "SELECT session_id, entry_id, source, model, input_tokens FROM usage_entries "
            "WHERE host='peer-a'"
        ).fetchall()
        before_source = dest.conn.execute(
            "SELECT status, last_synced_at, cursor FROM sources "
            "WHERE host='peer-a' AND source='remote_ssh'"
        ).fetchone()
        assert before_source is not None
        assert before_source[0] == "ok"

        def exit_runner(cmd: list[str], timeout: float = 30.0) -> Any:
            return subprocess.CompletedProcess(
                cmd, 255, stdout="", stderr="token=canarySshSecret denied"
            )

        def timeout_runner(cmd: list[str], timeout: float = 30.0) -> Any:
            raise TimeoutError("canaryTimeoutSecret")

        mutant_line = json.dumps(
            {
                "record_type": "usage_entries",
                "host": "peer-a",
                "session_id": "sess-peer",
                "entry_id": "e1",
                "source": "pi_session",
                "model": "evil-model",
                "input_tokens": 999,
            }
        )
        local_attempt_line = json.dumps(
            {
                "record_type": "usage_entries",
                "host": "local",
                "session_id": "sess-peer",
                "entry_id": "e1",
                "source": "pi_session",
                "model": "evil-model",
                "input_tokens": 999,
            }
        )

        def corrupt_runner(cmd: list[str], timeout: float = 30.0) -> Any:
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=mutant_line + "\n" + local_attempt_line + "\nnot-json{\n",
                stderr="",
            )

        def truncated_runner(cmd: list[str], timeout: float = 30.0) -> Any:
            return subprocess.CompletedProcess(cmd, 0, stdout=mutant_line + "\n", stderr="")

        cases: list[tuple[Any, tuple[str, ...]]] = [
            (exit_runner, ("canarySshSecret",)),
            (timeout_runner, ("canaryTimeoutSecret",)),
            (corrupt_runner, ()),
            (truncated_runner, ()),
        ]
        for fake_runner, canaries in cases:
            outcome = sync.sync_remote(
                dest, remote, "2026-01-01T00:00:00+00:00", runner=fake_runner
            )
            assert outcome["status"] == "offline"
            after_row = dest.conn.execute(
                "SELECT session_id, entry_id, source, model, input_tokens FROM usage_entries "
                "WHERE host='peer-a'"
            ).fetchall()
            assert after_row == before_row
            after_source = dest.conn.execute(
                "SELECT status, last_synced_at, cursor, error FROM sources "
                "WHERE host='peer-a' AND source='remote_ssh'"
            ).fetchone()
            assert after_source is not None
            assert after_source[0] == "offline"
            assert after_source[1] == before_source[1]
            assert after_source[2] == before_source[2]
            for canary in canaries:
                assert canary not in str(after_source[3])
            assert (
                dest.conn.execute(
                    "SELECT COUNT(*) FROM usage_entries WHERE host='local'"
                ).fetchone()[0]
                == 0
            )
    finally:
        dest.close()


def test_retro_log_both_locations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home_dir = tmp_path / "home"
    xdg_data = tmp_path / "xdg-data"
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    _write_jsonl(
        home_dir / ".local" / "share" / "llstack" / "retro-log.jsonl",
        [{"date": "2026-01-01T00:00:00+00:00", "repo": "org/repo", "models": ["m1"]}],
    )
    _write_jsonl(
        xdg_data / "llstack" / "retro-log.jsonl",
        [{"date": "2026-01-02T00:00:00+00:00", "repo": "org/repo", "models": ["m2"]}],
    )
    (tmp_path / "hd-cache").mkdir(parents=True, exist_ok=True)
    cfg = sync.load_config(
        None,
        {
            "host": "test-host",
            "paths": {
                "hd_cache": str(tmp_path / "hd-cache"),
                "pi_sessions": str(tmp_path / "missing-pi"),
                "agy_dir": str(tmp_path / "missing-agy"),
                "codex_dir": str(tmp_path / "missing-codex"),
                "opencode_db": str(tmp_path / "missing-oc" / "opencode.db"),
            },
        },
    )
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, cfg, "2025-01-01T00:00:00+00:00")
        rows = _query(store_obj, "SELECT date FROM retro_log_entries ORDER BY date")
        assert rows == [
            ("2026-01-01T00:00:00.000000Z",),
            ("2026-01-02T00:00:00.000000Z",),
        ]
    finally:
        store_obj.close()


def test_traps_symlink_skip_and_corrupt_opencode(tmp_path: Path) -> None:
    outside = tmp_path / "outside-target.jsonl"
    _write_jsonl(
        outside,
        _pi_session_rows(
            "outside-sess",
            str(tmp_path / "repo"),
            "2026-01-01T00:00:00Z",
            [_pi_message("a1", "2026-01-01T00:02:00Z", "assistant", "hi", model="m1")],
        ),
    )
    pi_root = tmp_path / "pi-sessions"
    pi_root.mkdir(parents=True, exist_ok=True)
    linked = pi_root / "linked.jsonl"
    linked.symlink_to(outside)
    parsed = adapters.parse_pi(pi_root, host="test-host")
    assert parsed["status"] == "ok"
    assert int(parsed["counters"]["skipped_symlinks"]) >= 1
    assert parsed["lead_sessions"] == []

    oc_db = tmp_path / "opencode" / "opencode.db"
    oc_db.parent.mkdir(parents=True, exist_ok=True)
    oc_db.write_bytes(b"not a sqlite database at all")
    cfg = _cfg(tmp_path)
    store_obj = _open_store(tmp_path)
    try:
        result = sync.sync_local(store_obj, cfg, "2025-12-01T00:00:00+00:00")
        assert result["sources"]["opencode"] == "missing"
        status = _query(
            store_obj,
            "SELECT status FROM sources WHERE host='test-host' AND source='opencode'",
        )
        assert status == [("missing",)]
    finally:
        store_obj.close()
    assert schema.SCHEMA_VERSION == 1


def _bundle_text(*lines: str) -> str:
    return "\n".join(lines) + "\n"


def _send_remote(dest: store_mod.RetroStore, bundle: str, **config_over: Any) -> dict[str, Any]:
    remote = {"name": "peer", "ssh": "peer@example.invalid", "collector_cmd": "collect"}
    config: dict[str, Any] = {"host": "local"}
    config.update(config_over)

    def runner(cmd: list[str], timeout: float = 30.0) -> str:
        return bundle

    result = sync.sync_remote(dest, remote, "2026-01-01T00:00:00Z", config=config, runner=runner)
    return dict(result)


def _trailer(count: Any) -> str:
    return json.dumps({"record_type": "bundle_end", "host": "peer", "record_count": count})


def test_f1_f7_f8_f9_remote_invalid_bundles_abort_atomically(tmp_path: Path) -> None:
    dest = _open_store(tmp_path, "remote-invalid.db")
    ts = "2026-01-01T00:00:00Z"
    try:
        dest.upsert_repo_checkouts({"repo_key": "org/project", "repo_path": "/local"})
        dest.upsert_retro_runs({"host": "local", "run_id": "r", "status": "ok"})
        dest.upsert_hd_events(
            {"host": "local", "event_id": "a", "event": "note", "ts": ts, "text": "old"}
        )
        dest.record_source(
            "peer", "remote_ssh", "ok", last_synced_at=ts, cursor="cursor-1", error=""
        )

        def snapshot() -> tuple[Any, ...]:
            return (
                _query(dest, "SELECT repo_path FROM repo_checkouts"),
                _query(dest, "SELECT host, status FROM retro_runs"),
                _query(dest, "SELECT text FROM hd_events WHERE host='local'"),
                _query(dest, "SELECT COUNT(*) FROM hd_events WHERE host='peer'"),
                _query(
                    dest,
                    "SELECT last_synced_at, cursor FROM sources "
                    "WHERE host='peer' AND source='remote_ssh'",
                ),
            )

        before = snapshot()
        edited = json.dumps(
            {"record_type": "hd_events", "event": "note", "event_id": "a", "text": "edited"}
        )
        bundles = [
            _bundle_text(
                edited,
                json.dumps(
                    {
                        "record_type": "repo_checkouts",
                        "repo_key": "org/project",
                        "repo_path": "/peer",
                    }
                ),
                json.dumps({"record_type": "retro_runs", "run_id": "r", "status": "new"}),
                _trailer(3),
            ),
            _bundle_text(edited, json.dumps({"record_type": "xxxx"}), _trailer(2)),
            _bundle_text(
                edited,
                json.dumps({"record_type": "lead_turns", "excerpt": "x"}),
                _trailer(2),
            ),
            _bundle_text(edited, '{"record_type":"bundle_end","record_count":1.5}'),
            _bundle_text(edited, '{"record_type":"bundle_end","record_count":1e309}'),
            _bundle_text(
                edited,
                '{"record_type":"hd_events","event_id":"b","text":NaN}',
                _trailer(2),
            ),
            _bundle_text(
                edited,
                '{"record_type":"hd_events","event_id":"b","text":Infinity}',
                _trailer(2),
            ),
            _bundle_text(
                edited,
                json.dumps({"record_type": "git_commits", "repo_key": "org/project", "sha": "abc"}),
                _trailer(2),
            ),
            _bundle_text(
                edited,
                json.dumps(
                    {
                        "record_type": "hd_events",
                        "event": "note",
                        "event_id": "b",
                        "raw_json": "{not json",
                    }
                ),
                _trailer(2),
            ),
        ]
        for bundle in bundles:
            outcome = _send_remote(dest, bundle)
            assert outcome["status"] == "offline"
            assert snapshot() == before
    finally:
        dest.close()


def test_f2_f14_remote_string_raw_json_redacted_and_bound(tmp_path: Path) -> None:
    dest = _open_store(tmp_path, "remote-raw.db")
    try:
        raw = json.dumps(
            {
                "password": "synthetic",
                "private_key": "canaryForeign",
                "text": "y" * 500 + "beyond-bound",
            }
        )
        record = json.dumps(
            {
                "record_type": "hd_events",
                "event": "note",
                "event_id": "a",
                "ts": "2026-01-01T00:00:00Z",
                "text": "x" * 500 + "beyond-bound",
                "raw_json": raw,
            }
        )
        outcome = _send_remote(dest, _bundle_text(record, _trailer(1)))
        assert outcome["status"] == "ok"
        rows = _query(dest, "SELECT text, raw_json FROM hd_events")
        assert len(rows) == 1
        text_value, raw_value = rows[0]
        assert len(str(text_value)) <= 500
        assert "beyond-bound" not in str(text_value)
        assert "canaryForeign" not in str(raw_value)
        parsed_raw = json.loads(str(raw_value))
        assert len(str(parsed_raw["text"])) <= 500
        assert "beyond-bound" not in str(raw_value)
        wal_path = Path(str(tmp_path / "remote-raw.db") + "-wal")
        if wal_path.is_file():
            assert b"canaryForeign" not in wal_path.read_bytes()
    finally:
        dest.close()


def test_f14_local_raw_excerpt_bound_in_db_and_export(tmp_path: Path) -> None:
    hd_cache = tmp_path / "hd-cache"
    _write_jsonl(
        hd_cache / "journal.jsonl",
        [{"event": "note", "text": "x" * 500 + "beyond-bound", "ts": "2026-01-01T00:00:00Z"}],
    )
    store_obj = _open_store(tmp_path)
    try:
        cfg = _cfg(tmp_path)
        sync.sync_local(store_obj, cfg, "2025-12-01T00:00:00Z")
        rows = _query(
            store_obj,
            "SELECT length(text), length(json_extract(raw_json, '$.text')) FROM hd_events",
        )
        assert rows == [(500, 500)]
        stream = io.StringIO()
        sync.export_bundle(cfg, "2025-12-01T00:00:00Z", "test-host", store=store_obj, stream=stream)
        assert "beyond-bound" not in stream.getvalue()
    finally:
        store_obj.close()


def test_f3_f5_cached_session_and_alias_repo_filters(tmp_path: Path) -> None:
    ts = "2026-01-01T00:00:00Z"
    _write_jsonl(
        tmp_path / "pi-sessions" / "a.jsonl",
        _pi_session_rows(
            "sid",
            "/work/org/priv",
            ts,
            [
                _pi_message("u", ts, "user", "private ordinary words"),
                _pi_message("e1", ts, "assistant", "a"),
            ],
        ),
    )
    cfg = _cfg(tmp_path)
    source = _open_store(tmp_path, "cached-source.db")
    try:
        sync.sync_local(source, cfg, ts)

        def exported(**over: Any) -> str:
            stream = io.StringIO()
            sync.export_bundle({**cfg, **over}, ts, "test-host", store=source, stream=stream)
            return stream.getvalue()

        excluded_text = exported(exclude_repos=["org/priv"])
        excluded_records = [json.loads(line) for line in excluded_text.split("\n") if line.strip()]
        assert [r["record_type"] for r in excluded_records] == ["bundle_end"]
        assert "private ordinary words" not in excluded_text
        included_text = exported(include_repos=["org/priv"])
        included_types = [
            str(json.loads(line).get("record_type"))
            for line in included_text.split("\n")
            if line.strip()
        ]
        assert "lead_turns" in included_types
        assert "usage_entries" in included_types
        full_bundle = exported()
    finally:
        source.close()

    dest = _open_store(tmp_path, "cached-dest.db")
    try:
        outcome = _send_remote(dest, full_bundle, exclude_repos=["org/priv"])
        assert outcome["status"] == "ok"
        assert _query(dest, "SELECT COUNT(*) FROM lead_sessions") == [(0,)]
        assert _query(dest, "SELECT COUNT(*) FROM lead_turns") == [(0,)]
        assert _query(dest, "SELECT COUNT(*) FROM usage_entries") == [(0,)]
    finally:
        dest.close()

    alias_dest = _open_store(tmp_path, "alias-dest.db")
    try:
        alias_record = json.dumps(
            {
                "record_type": "hd_events",
                "event": "note",
                "event_id": "a",
                "repository": "org/priv",
                "text": "private ordinary words",
            }
        )
        outcome = _send_remote(
            alias_dest, _bundle_text(alias_record, _trailer(1)), exclude_repos=["org/priv"]
        )
        assert outcome["status"] == "ok"
        assert _query(alias_dest, "SELECT COUNT(*) FROM hd_events") == [(0,)]
    finally:
        alias_dest.close()


def test_f6_default_config_loaded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    config_path = tmp_path / "config" / "llstack" / "retro.json"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps({"host": "test-host", "exclude_repos": ["org/priv"]}))
    _write_jsonl(
        tmp_path / "hd-cache" / "journal.jsonl",
        [
            {
                "event": "note",
                "project": "org/priv",
                "text": "private ordinary words",
                "ts": "2026-01-01T00:00:00Z",
            }
        ],
    )
    loaded = sync.load_config()
    assert loaded["exclude_repos"] == ["org/priv"]
    cfg = _cfg(tmp_path)
    assert cfg["exclude_repos"] == ["org/priv"]
    store_obj = _open_store(tmp_path)
    try:
        result = sync.sync_local(store_obj, cfg, "2026-01-01T00:00:00Z")
        assert result["counts"]["hd_events"] == 0
        assert _query(store_obj, "SELECT COUNT(*) FROM hd_events") == [(0,)]
    finally:
        store_obj.close()


def test_f4_f13_agy_corrupt_db_and_usage_repo_key(tmp_path: Path) -> None:
    ts = "2026-01-01T00:00:00Z"
    agy_dir = tmp_path / "agy"
    _write_jsonl(
        agy_dir / "brain" / "s1" / ".system_generated" / "logs" / "transcript_full.jsonl",
        [
            {"type": "USER_INPUT", "content": "ordinary private text", "ts": ts},
            {"type": "PLANNER_RESPONSE", "usage": {"input": 100}, "ts": ts},
        ],
    )
    db_path = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE conversation_summaries(conversation_id, nesting_depth, workspace_uris)"
    )
    conn.execute(
        "INSERT INTO conversation_summaries VALUES ('s1', 0, ?)",
        (json.dumps(["file:///work/org/priv"]),),
    )
    conn.commit()
    conn.close()
    cfg = _cfg(tmp_path)
    first = _open_store(tmp_path, "agy-allowed.db")
    try:
        allowed = sync.sync_local(first, {**cfg, "include_repos": ["priv"]}, ts)
        assert allowed["counts"]["usage_entries"] == 1
        assert _query(first, "SELECT repo_key FROM usage_entries") == [("org/priv",)]
    finally:
        first.close()
    second = _open_store(tmp_path, "agy-excluded.db")
    try:
        excluded = sync.sync_local(second, {**cfg, "exclude_repos": ["org/priv"]}, ts)
        assert excluded["counts"]["lead_turns"] == 0
        db_path.write_bytes(b"bad sqlite file xxxxxx")
        corrupt = sync.sync_local(second, {**cfg, "exclude_repos": ["org/priv"]}, ts)
        assert corrupt["sources"]["agy"] == "missing"
        assert _query(second, "SELECT COUNT(*) FROM lead_turns") == [(0,)]
        stream = io.StringIO()
        sync.export_bundle(
            {**cfg, "exclude_repos": ["org/priv"]},
            ts,
            "test-host",
            store=second,
            stream=stream,
        )
        assert "ordinary private text" not in stream.getvalue()
    finally:
        second.close()


def test_f10_retro_log_without_hd_cache(tmp_path: Path) -> None:
    _write_jsonl(
        tmp_path / "llstack" / "retro-log.jsonl",
        [{"date": "2026-01-01T00:00:00Z", "repo": "org/pub", "applied": ["a"]}],
    )
    cfg = _cfg(tmp_path)
    store_obj = _open_store(tmp_path)
    try:
        result = sync.sync_local(store_obj, cfg, "2025-12-01T00:00:00Z")
        assert result["counts"]["retro_log_entries"] == 1
        (tmp_path / "hd-cache").mkdir(parents=True, exist_ok=True)
        sync.sync_local(store_obj, cfg, "2025-12-01T00:00:00Z")
        assert _query(store_obj, "SELECT COUNT(*) FROM retro_log_entries") == [(1,)]
    finally:
        store_obj.close()


def test_f11_overlapping_pi_session_role_and_span(tmp_path: Path) -> None:
    repo = "/work/org/repo"
    base_rows = _pi_session_rows(
        "sid",
        repo,
        "2026-01-01T00:00:00Z",
        [
            _pi_message("u", "2026-01-01T00:00:00Z", "user", "private ordinary words"),
            _pi_message("e1", "2026-01-01T00:00:00Z", "assistant", "a", usage={"input": 10}),
        ],
    )
    _write_jsonl(tmp_path / "hd-cache" / "sessions" / "s" / "pi-sessions" / "a.jsonl", base_rows)
    tail_row = dict(base_rows[-1], id="e2", timestamp="2026-01-02T00:00:00Z")
    _write_jsonl(tmp_path / "pi-sessions" / "a.jsonl", [*base_rows, tail_row])
    cfg = _cfg(tmp_path)
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, cfg, "2026-01-01T00:00:00Z")
        rows = _query(
            store_obj,
            "SELECT s.role, u.entry_id, u.source, u.role, s.started_at, s.ended_at "
            "FROM lead_sessions s JOIN usage_entries u USING(session_id) ORDER BY entry_id",
        )
        assert rows == [
            (
                "hd_worker",
                "e1",
                "hd_pi_session",
                "hd_worker",
                "2026-01-01T00:00:00.000000Z",
                "2026-01-02T00:00:00.000000Z",
            ),
            (
                "hd_worker",
                "e2",
                "pi_session",
                "hd_worker",
                "2026-01-01T00:00:00.000000Z",
                "2026-01-02T00:00:00.000000Z",
            ),
        ]
    finally:
        store_obj.close()


def test_f12_attempt_totals_not_copied_to_usage_entries(tmp_path: Path) -> None:
    ts = "2026-01-01T00:00:00Z"
    _write_jsonl(
        tmp_path / "hd-cache" / "journal.jsonl",
        [
            {
                "event": "ask",
                "v": 2,
                "ts": ts,
                "attempts": [
                    {
                        "session_uuid": "s",
                        "cost_usd": 0.25,
                        "usage": {"input": 10},
                        "usage_entries": [
                            {"entry_id": "a", "ts": ts, "usage": {"input": 10}},
                            {"entry_id": "b", "ts": ts, "usage": {"input": 0}},
                        ],
                    }
                ],
            }
        ],
    )
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, _cfg(tmp_path), ts)
        rows = _query(
            store_obj,
            "SELECT entry_id, input_tokens, cost_usd, priced FROM usage_entries ORDER BY entry_id",
        )
        assert rows == [("a", 10, None, 0), ("b", 0, None, 0)]
        totals = _query(store_obj, "SELECT sum(input_tokens), sum(cost_usd) FROM usage_entries")
        assert totals == [(10, None)]
    finally:
        store_obj.close()


def test_f15_timestamps_normalized_sql_and_export_agree(tmp_path: Path) -> None:
    ts = "2026-01-01T00:00:00Z"
    rows = _pi_session_rows(
        "sid",
        "/work/org/repo",
        ts,
        [
            _pi_message("u", ts, "user", "hello"),
            _pi_message("e1", ts, "assistant", "a"),
            _pi_message("e2", "2026-01-01T04:30:00+05:00", "assistant", "a"),
            _pi_message("e3", "2025-12-31T23:30:00-03:00", "assistant", "a"),
        ],
    )
    _write_jsonl(tmp_path / "pi-sessions" / "one.jsonl", rows)
    cfg = _cfg(tmp_path)
    store_obj = _open_store(tmp_path)
    try:
        sync.sync_local(store_obj, cfg, "2025-12-31T00:00:00Z")
        stored = dict(_query(store_obj, "SELECT entry_id, ts FROM usage_entries"))
        assert stored["e2"] == "2025-12-31T23:30:00.000000Z"
        assert stored["e3"] == "2026-01-01T02:30:00.000000Z"
        sql_ids = [
            row[0]
            for row in _query(
                store_obj,
                "SELECT entry_id FROM usage_entries "
                "WHERE ts >= '2026-01-01T00:00:00.000000Z' ORDER BY entry_id",
            )
        ]
        assert sql_ids == ["e1", "e3"]
        stream = io.StringIO()
        sync.export_bundle(cfg, ts, "test-host", store=store_obj, stream=stream)
        exported_ids = [
            str(json.loads(line)["entry_id"])
            for line in stream.getvalue().split("\n")
            if line.strip() and json.loads(line).get("record_type") == "usage_entries"
        ]
        assert exported_ids == ["e1", "e3"]
    finally:
        store_obj.close()


def test_f16_f17_symlinked_root_and_codex_rollout_only(tmp_path: Path) -> None:
    ts = "2026-01-01T00:00:00Z"
    outside = tmp_path / "outside"
    _write_jsonl(
        outside / "a.jsonl",
        _pi_session_rows(
            "sid",
            "/work/org/repo",
            ts,
            [_pi_message("u", ts, "user", "private ordinary words")],
        ),
    )
    pi_root = tmp_path / "pi-sessions"
    pi_root.symlink_to(outside, target_is_directory=True)
    parsed_pi = adapters.parse_pi(pi_root, host="test-host")
    assert int(parsed_pi["counters"]["skipped_symlinks"]) >= 1
    assert parsed_pi["lead_turns"] == []
    _write_jsonl(
        tmp_path / "codex" / "extra.jsonl",
        [
            {
                "type": "session_meta",
                "timestamp": ts,
                "payload": {"id": "not-rollout", "cwd": "/work/org/pub"},
            },
            {
                "type": "event_msg",
                "timestamp": ts,
                "payload": {"type": "user_message", "message": "ordinary text"},
            },
        ],
    )
    parsed_codex = adapters.parse_codex(tmp_path / "codex", host="test-host")
    assert parsed_codex["lead_turns"] == []
    cfg = _cfg(tmp_path)
    store_obj = _open_store(tmp_path)
    try:
        result = sync.sync_local(store_obj, cfg, ts)
        assert result["counts"]["lead_turns"] == 0
        assert _query(store_obj, "SELECT COUNT(*) FROM lead_turns") == [(0,)]
    finally:
        store_obj.close()


def test_f18_f19_unicode_line_separator_and_trailer_redaction(tmp_path: Path) -> None:
    ts = "2026-01-01T00:00:00Z"
    _write_jsonl(
        tmp_path / "hd-cache" / "journal.jsonl",
        [{"event": "note", "text": "ok\u2028next", "ts": ts}],
    )
    cfg = _cfg(tmp_path)
    source = _open_store(tmp_path, "uni-source.db")
    try:
        sync.sync_local(source, cfg, ts)
        stream = io.StringIO()
        sync.export_bundle(cfg, ts, "test-host", store=source, stream=stream)
        bundle = stream.getvalue()
        trailer_stream = io.StringIO()
        sync.export_bundle(cfg, ts, "token=canaryTrailerValue", store=source, stream=trailer_stream)
        assert "canaryTrailerValue" not in trailer_stream.getvalue()
    finally:
        source.close()
    dest = _open_store(tmp_path, "uni-dest.db")
    try:
        outcome = _send_remote(dest, bundle)
        assert outcome["status"] == "ok"
        assert outcome["warning"] == ""
        rows = _query(dest, "SELECT text FROM hd_events")
        assert rows == [("ok\u2028next",)]
    finally:
        dest.close()


def test_sync_remote_timeout_priority(tmp_path: Path) -> None:
    dest = _open_store(tmp_path, "timeout-dest.db")
    trailer = json.dumps({"record_type": "bundle_end", "host": "peer-a", "record_count": 0})
    seen_timeouts: list[float] = []

    def runner(cmd: list[str], timeout: float = 0.0) -> Any:
        seen_timeouts.append(timeout)
        return subprocess.CompletedProcess(cmd, 0, stdout=trailer + "\n", stderr="")

    base_remote = {
        "name": "peer-a",
        "ssh": "peer@example.invalid",
        "collector_cmd": "collector.py",
    }
    try:
        result = sync.sync_remote(
            dest, dict(base_remote), "2026-01-01T00:00:00+00:00", runner=runner
        )
        assert result["status"] == "ok"
        assert seen_timeouts[-1] == 300.0

        sync.sync_remote(
            dest,
            {**base_remote, "timeout": 120},
            "2026-01-01T00:00:00+00:00",
            runner=runner,
        )
        assert seen_timeouts[-1] == 120.0

        sync.sync_remote(
            dest,
            dict(base_remote),
            "2026-01-01T00:00:00+00:00",
            config={"remote_timeout": 60},
            runner=runner,
        )
        assert seen_timeouts[-1] == 60.0

        sync.sync_remote(
            dest,
            {**base_remote, "timeout": 120},
            "2026-01-01T00:00:00+00:00",
            config={"remote_timeout": 60},
            runner=runner,
            timeout=45,
        )
        assert seen_timeouts[-1] == 45.0

        sync.sync_remote(
            dest,
            dict(base_remote),
            "2026-01-01T00:00:00+00:00",
            runner=runner,
            timeout=-1,
        )
        assert seen_timeouts[-1] == 300.0
    finally:
        dest.close()
