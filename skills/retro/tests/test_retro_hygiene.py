from __future__ import annotations

import ast
import json
import re
import sqlite3
import sys
from pathlib import Path

import pytest
from retrolib import schema

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

AUTHOR_PATH = re.compile(r"/(?:home|Users)/[^/\s]+/")
HARDWIRED_MODEL = re.compile(r"opencode-go|deepseek|qwen|anthropic/|openai/")
HARDWIRED_HOST = re.compile(r"work-pc")
HDLIB_IMPORT = re.compile(r"^\s*(?:from|import)\s+hdlib\b", re.MULTILINE)


def retro_sources() -> list[Path]:
    files: list[Path] = []
    for path in sorted(SKILL.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(SKILL)
        if "tests" in relative.parts or "__pycache__" in relative.parts:
            continue
        if path.suffix not in (".py", ".md"):
            continue
        files.append(path)
    return files


def _hits(pattern: re.Pattern[str]) -> list[str]:
    hits: list[str] = []
    for path in retro_sources():
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(SKILL)}:{number}: {line}")
    return hits


def test_retro_no_author_paths() -> None:
    assert retro_sources()
    assert not _hits(AUTHOR_PATH)


def test_retro_no_hardwired_models() -> None:
    assert not _hits(HARDWIRED_MODEL)


def test_retro_no_hardwired_hostnames() -> None:
    assert not _hits(HARDWIRED_HOST)


def _hdlib_import_names(source: str) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(
                alias.name
                for alias in node.names
                if alias.name == "hdlib" or alias.name.startswith("hdlib.")
            )
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "hdlib" or module.startswith("hdlib."):
                names.append(module)
    return names


def test_retro_no_hdlib_imports() -> None:
    hits: list[str] = []
    for path in retro_sources():
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix == ".py":
            for name in _hdlib_import_names(text):
                hits.append(f"{path.relative_to(SKILL)}: import {name}")
        else:
            for match in HDLIB_IMPORT.finditer(text):
                hits.append(f"{path.relative_to(SKILL)}: {match.group(0)}")
    assert not hits


def test_hdlib_import_detector_catches_second_module() -> None:
    assert _hdlib_import_names("import os, hdlib") == ["hdlib"]
    assert _hdlib_import_names("import sys; import hdlib") == ["hdlib"]
    assert _hdlib_import_names("from hdlib import locks") == ["hdlib"]
    assert _hdlib_import_names("import os") == []


def test_normalize_repo_key_remote_urls() -> None:
    assert schema.normalize_repo_key("git@github.com:org/repo.git") == "org/repo"
    assert schema.normalize_repo_key("https://github.com/org/repo.git") == "org/repo"
    assert schema.normalize_repo_key("https://github.com/org/repo") == "org/repo"
    assert schema.normalize_repo_key("ssh://git@github.com/org/repo.git") == "org/repo"
    assert schema.normalize_repo_key("org/repo") == "org/repo"


def test_normalize_repo_key_local_paths() -> None:
    assert schema.normalize_repo_key("/tmp/checkouts/myrepo") == "myrepo"
    assert schema.normalize_repo_key("/tmp/checkouts/myrepo.git") == "myrepo"
    assert schema.normalize_repo_key("myrepo") == "myrepo"
    assert schema.normalize_repo_key("") == ""


def test_repo_allowed() -> None:
    assert schema.repo_allowed("org/priv", None, ["org/priv"]) is False
    assert schema.repo_allowed("org/pub", ["org/pub"], None) is True
    assert schema.repo_allowed("org/other", ["org/pub"], None) is False
    assert schema.repo_allowed("org/pub", None, None) is True
    assert schema.repo_allowed("org/pub", ["org/pub"], ["org/pub"]) is False


def test_redact_text() -> None:
    assert "canaryBearer" not in schema.redact_text("Authorization: Bearer canaryBearer")
    assert "canaryPass" not in schema.redact_text("https://user:canaryPass@example.invalid/x")
    assert "canaryToken" not in schema.redact_text("token=canaryToken")
    assert "sk-canary123456" not in schema.redact_text("sk-canary123456")
    assert "ghp_canary1234567890" not in schema.redact_text("ghp_canary1234567890")
    assert "AKIAIOSFODNN7EXAMPLE" not in schema.redact_text("AKIAIOSFODNN7EXAMPLE")
    assert schema.redact_text("plain text") == "plain text"


def test_normalize_repo_key_scp_alias_and_local_paths() -> None:
    assert schema.normalize_repo_key("gh:org/priv.git") == "org/priv"
    assert schema.repo_allowed("gh:org/priv.git", None, ["org/priv"]) is False
    assert schema.normalize_repo_key("tmp/checkouts/priv.git") == "priv"
    assert schema.normalize_repo_key("./tmp/checkouts/priv.git") == "priv"
    assert schema.normalize_repo_key("org/repo") == "org/repo"
    assert schema.normalize_repo_key("/tmp/a/b") == "b"
    assert schema.normalize_repo_key("~/a/b") == "b"
    assert schema.normalize_repo_key("../a/b") == "b"


def test_redact_obj_compound_credentials_and_token_metrics() -> None:
    value = {
        "check": "DB_PASSWORD=canaryDb run",
        "note": "GITHUB_TOKEN=canaryGh",
        "escaped": r'{"password": "x\"canaryEscaped"}',
        "nested": [{"x-api-key": ["canaryList"], "password": 123456}],
        "input_tokens": 500,
        "output_tokens": 120,
        "cache_read_tokens": 10,
        "cache_write_tokens": 20,
        "total_tokens": 650,
        "tokens": {"input": 500},
        "tokens_json": '{"input": 500}',
        "token_count": 3,
    }
    redacted = schema.redact_obj(value)
    serialized = json.dumps(redacted)
    for canary in ("canaryDb", "canaryGh", "canaryEscaped", "canaryList", "123456"):
        assert canary not in serialized
    assert redacted["nested"] == [{"x-api-key": ["[REDACTED]"], "password": "[REDACTED]"}]
    assert redacted["input_tokens"] == 500
    assert redacted["output_tokens"] == 120
    assert redacted["cache_read_tokens"] == 10
    assert redacted["cache_write_tokens"] == 20
    assert redacted["total_tokens"] == 650
    assert redacted["tokens"] == {"input": 500}
    assert redacted["tokens_json"] == '{"input": 500}'
    assert redacted["token_count"] == 3


def test_redact_obj() -> None:
    value = {
        "nested": ["Bearer canaryBearer", "https://u:canaryPass@h/x", "token=canaryToken"],
        "text": "sk-canary123456",
        "token": "canaryPlain",
        "count": 3,
    }
    redacted = schema.redact_obj(value)
    serialized = json.dumps(redacted)
    for canary in (
        "canaryBearer",
        "canaryPass",
        "canaryToken",
        "sk-canary123456",
        "canaryPlain",
    ):
        assert canary not in serialized
    assert redacted["count"] == 3


def test_bound_excerpt() -> None:
    assert len(schema.bound_excerpt("a" * 600)) == 500
    assert schema.bound_excerpt("short") == "short"
    assert schema.bound_excerpt("abcdef", limit=3) == "abc"


def test_init_db_creates_schema(tmp_path: Path) -> None:
    conn = schema.init_db(schema.connect_db(tmp_path / "retro.db"))
    try:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert tables == {
            "schema_meta",
            "sources",
            "hd_events",
            "hd_reviews",
            "retro_log_entries",
            "lead_sessions",
            "lead_turns",
            "usage_entries",
            "repo_checkouts",
            "git_commits",
            "gh_prs",
            "gh_issues",
            "retro_runs",
        }
        assert schema.SOURCE_PRECEDENCE == {
            "hd_journal": 3,
            "hd_pi_session": 2,
            "pi_session": 1,
            "agy": 1,
            "codex": 1,
            "opencode": 1,
        }
        row = conn.execute("SELECT value FROM schema_meta WHERE key = 'schema_version'").fetchone()
        assert row is not None
        assert int(row[0]) == 1
        assert schema.SCHEMA_VERSION == 1
        usage_pk = [
            row[1] for row in conn.execute("PRAGMA table_info(usage_entries)").fetchall() if row[5]
        ]
        usage_pk_sorted = [
            item[1]
            for item in sorted(
                (
                    row
                    for row in conn.execute("PRAGMA table_info(usage_entries)").fetchall()
                    if row[5]
                ),
                key=lambda item: item[5],
            )
        ]
        assert usage_pk_sorted == ["host", "session_id", "entry_id"]
        assert usage_pk == ["host", "session_id", "entry_id"]
        checkout_columns = [
            row[1] for row in conn.execute("PRAGMA table_info(repo_checkouts)").fetchall()
        ]
        assert checkout_columns == ["repo_key", "repo_path", "updated_at"]
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
            ).fetchall()
        }
        assert {
            "idx_hd_events_ts",
            "idx_usage_entries_ts",
            "idx_lead_turns_ts",
            "idx_git_commits_ts",
            "idx_gh_prs_merged_at",
        } <= indexes
        for source in ("hd_journal", "hd_pi_session", "pi_session", "agy", "codex", "opencode"):
            conn.execute(
                "INSERT INTO usage_entries (host, session_id, entry_id, source)"
                " VALUES (?, ?, ?, ?)",
                ("h1", "s1", f"e-{source}", source),
            )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO usage_entries (host, session_id, entry_id, source)"
                " VALUES ('h1', 's1', 'bad', 'bogus')"
            )
        conn.rollback()
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()


def test_connect_db_memory_and_idempotent_init() -> None:
    conn = schema.init_db(schema.connect_db(":memory:"))
    try:
        schema.init_db(conn)
        assert isinstance(conn, sqlite3.Connection)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("git@github.com:org/repo.git", "org/repo"),
        ("https://github.com/org/repo.git", "org/repo"),
        ("git@g:org/priv.git", "org/priv"),
        ("git@intranet:priv", "priv"),
        ("gh:org/priv.git", "org/priv"),
    ],
)
def test_normalize_repo_key_acceptance(value: str, expected: str) -> None:
    assert schema.normalize_repo_key(value) == expected


def test_redact_obj_plural_secret_tokens_and_linear_runtime() -> None:
    import time

    redacted = schema.redact_obj(
        {
            "access_tokens": "canaryA",
            "refresh_tokens": ["canaryB"],
            "input_tokens": 123,
            "cache_read_tokens": 456,
        }
    )
    assert redacted == {
        "access_tokens": "[REDACTED]",
        "refresh_tokens": ["[REDACTED]"],
        "input_tokens": 123,
        "cache_read_tokens": 456,
    }
    started = time.monotonic()
    assert schema.redact_text("A" * 16384) == "A" * 16384
    assert time.monotonic() - started < 0.2


def test_redact_session_key_assignments() -> None:
    redacted = schema.redact_text(
        'export BW_SESSION="fakeValue1234567890" $env:BW_SESSION="fakeValue1234567890" '
        "session_key=abc123456"
    )
    assert "fakeValue1234567890" not in redacted
    assert "abc123456" not in redacted
    assert redacted.count("[REDACTED]") == 3
    assert "session_token=zzz999888" not in schema.redact_text("session_token=zzz999888")
    assert schema.redact_text("session_id=abc") == "session_id=abc"
    assert schema.redact_obj({"bw_session": "abc"}) == {"bw_session": "[REDACTED]"}
    assert schema.redact_obj({"session_key": "abc"}) == {"session_key": "[REDACTED]"}
    assert schema.redact_obj({"session_id": "keep"}) == {"session_id": "keep"}
