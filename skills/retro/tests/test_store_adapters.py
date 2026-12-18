from __future__ import annotations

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
            "WHERE session_id='week-sess' AND ts >= '2026-01-05T00:00:00Z'",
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
        assert retro_rows == [("2025-12-31T00:00:00+00:00", "2025-12-31T00:00:00+00:00")]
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
        assert rows == [("2026-01-01T00:00:00+00:00",), ("2026-01-02T00:00:00+00:00",)]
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
