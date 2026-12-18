from __future__ import annotations

import re
import sqlite3
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

SCHEMA_VERSION = 1
EXCERPT_LIMIT = 500
SOURCE_PRECEDENCE: dict[str, int] = {
    "hd_journal": 3,
    "hd_pi_session": 2,
    "pi_session": 1,
    "agy": 1,
    "codex": 1,
    "opencode": 1,
}

_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])((?:\$env:)?[A-Za-z0-9_-]*?(?:authorization|proxy-authorization|x-api-key|"
    r"api[-_]?key|access[-_]?token|refresh[-_]?token|id[-_]?token|client[-_]?secret|secret|"
    r"bw[-_]?session|session[-_]?key|session[-_]?token|password|token))\b"
    r"[\"']?(\s*[:=]\s*)(?!\[REDACTED\])(?:\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|[^\s,;}\]\n]+)"
)
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic)\s+(?!\[REDACTED\])[A-Za-z0-9._~+/=-]+")
_API_TOKEN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{10,}|github_pat_[A-Za-z0-9_]{10,}|"
    r"AIza[0-9A-Za-z_-]{20,}|AKIA[0-9A-Z]{16})\b"
)
_URL_CREDENTIALS = re.compile(r"://(?!\[REDACTED\]@)[^/\s@]+@")
_SCP_REMOTE = re.compile(r"^(?:(?P<user>[^@/]+)@)?(?P<host>[^:/]+):(?P<path>.+)$")
_TOKEN_METRIC_KEYS = frozenset(
    {
        "tokens",
        "tokensjson",
        "tokencount",
        "totaltokens",
        "inputtokens",
        "outputtokens",
        "cachereadtokens",
        "cachewritetokens",
        "prompttokens",
        "completiontokens",
        "reasoningtokens",
        "cachedtokens",
    }
)
_SENSITIVE_KEY_PHRASES = (
    "authorization",
    "bwsession",
    "sessionkey",
    "sessiontoken",
    "apikey",
    "accesstoken",
    "refreshtoken",
    "idtoken",
    "clientsecret",
    "password",
    "passwd",
    "secret",
    "privatekey",
    "credential",
    "token",
)

_DDL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sources (
    host TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('ok', 'offline', 'missing')),
    last_synced_at TEXT NOT NULL DEFAULT '',
    cursor TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (host, source)
);
CREATE TABLE IF NOT EXISTS hd_events (
    host TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event TEXT NOT NULL,
    ts TEXT NOT NULL DEFAULT '',
    lead_session TEXT NOT NULL DEFAULT '',
    repo_key TEXT NOT NULL DEFAULT '',
    repo_root TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    harness TEXT NOT NULL DEFAULT '',
    slot TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    thinking TEXT NOT NULL DEFAULT '',
    review_id TEXT NOT NULL DEFAULT '',
    ask_id TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    final_outcome TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host, event_id)
);
CREATE INDEX IF NOT EXISTS idx_hd_events_ts ON hd_events (ts);
CREATE TABLE IF NOT EXISTS hd_reviews (
    host TEXT NOT NULL,
    review_key TEXT NOT NULL,
    review_id TEXT NOT NULL DEFAULT '',
    repo_key TEXT NOT NULL DEFAULT '',
    branch TEXT NOT NULL DEFAULT '',
    head TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    target TEXT NOT NULL DEFAULT '',
    ts TEXT,
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host, review_key)
);
CREATE TABLE IF NOT EXISTS retro_log_entries (
    host TEXT NOT NULL,
    entry_key TEXT NOT NULL,
    repo_key TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL DEFAULT '',
    date TEXT NOT NULL DEFAULT '',
    models_json TEXT NOT NULL DEFAULT '[]',
    applied_json TEXT NOT NULL DEFAULT '[]',
    rejected_json TEXT NOT NULL DEFAULT '[]',
    open_json TEXT NOT NULL DEFAULT '[]',
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host, entry_key)
);
CREATE TABLE IF NOT EXISTS lead_sessions (
    host TEXT NOT NULL,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT '',
    repo_key TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    cwd TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    ended_at TEXT NOT NULL DEFAULT '',
    models_json TEXT NOT NULL DEFAULT '[]',
    tokens_json TEXT NOT NULL DEFAULT '{}',
    cost_usd REAL,
    compactions INTEGER NOT NULL DEFAULT 0,
    human_turns INTEGER NOT NULL DEFAULT 0,
    tool_calls INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host, harness, session_id)
);
CREATE TABLE IF NOT EXISTS lead_turns (
    host TEXT NOT NULL,
    harness TEXT NOT NULL,
    session_id TEXT NOT NULL,
    turn_id TEXT NOT NULL,
    ts TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    repo_key TEXT NOT NULL DEFAULT '',
    excerpt TEXT NOT NULL DEFAULT '',
    is_gate_feedback INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (host, harness, session_id, turn_id)
);
CREATE INDEX IF NOT EXISTS idx_lead_turns_ts ON lead_turns (ts);
CREATE TABLE IF NOT EXISTS usage_entries (
    host TEXT NOT NULL,
    session_id TEXT NOT NULL,
    entry_id TEXT NOT NULL,
    source TEXT NOT NULL CHECK (
        source IN ('hd_journal', 'hd_pi_session', 'pi_session', 'agy', 'codex', 'opencode')
    ),
    harness TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    repo_key TEXT NOT NULL DEFAULT '',
    ts TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cache_read_tokens INTEGER NOT NULL DEFAULT 0,
    cache_write_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    priced INTEGER NOT NULL DEFAULT 0,
    ask_id TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (host, session_id, entry_id)
);
CREATE INDEX IF NOT EXISTS idx_usage_entries_ts ON usage_entries (ts);
CREATE TABLE IF NOT EXISTS repo_checkouts (
    repo_key TEXT PRIMARY KEY,
    repo_path TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS git_commits (
    repo_key TEXT NOT NULL,
    sha TEXT NOT NULL,
    parent_shas_json TEXT NOT NULL DEFAULT '[]',
    ts TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    is_revert INTEGER NOT NULL DEFAULT 0,
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    added_lines INTEGER NOT NULL DEFAULT 0,
    deleted_lines INTEGER NOT NULL DEFAULT 0,
    merge_base_refs TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (repo_key, sha)
);
CREATE INDEX IF NOT EXISTS idx_git_commits_ts ON git_commits (ts);
CREATE TABLE IF NOT EXISTS gh_prs (
    repo_key TEXT NOT NULL,
    number INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    head_ref TEXT NOT NULL DEFAULT '',
    base_ref TEXT NOT NULL DEFAULT '',
    merge_commit_sha TEXT NOT NULL DEFAULT '',
    commit_shas_json TEXT NOT NULL DEFAULT '[]',
    changed_files_json TEXT NOT NULL DEFAULT '[]',
    closing_issues_json TEXT NOT NULL DEFAULT '[]',
    labels_json TEXT NOT NULL DEFAULT '[]',
    review_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    merged_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT '',
    reopened_events_json TEXT NOT NULL DEFAULT '[]',
    rework_label_events_json TEXT NOT NULL DEFAULT '[]',
    url TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (repo_key, number)
);
CREATE INDEX IF NOT EXISTS idx_gh_prs_merged_at ON gh_prs (merged_at);
CREATE TABLE IF NOT EXISTS gh_issues (
    repo_key TEXT NOT NULL,
    number INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    labels_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT '',
    closed_at TEXT NOT NULL DEFAULT '',
    reopened_events_json TEXT NOT NULL DEFAULT '[]',
    rework_label_events_json TEXT NOT NULL DEFAULT '[]',
    url TEXT NOT NULL DEFAULT '',
    raw_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (repo_key, number)
);
CREATE TABLE IF NOT EXISTS retro_runs (
    run_id TEXT PRIMARY KEY,
    host TEXT NOT NULL DEFAULT '',
    since_ts TEXT NOT NULL DEFAULT '',
    until_ts TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    summary_json TEXT NOT NULL DEFAULT '{}'
);
"""


def connect_db(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path))
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA foreign_keys=ON")
    return connection


def init_db(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.executescript(_DDL)
    conn.execute(
        "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return conn


def _is_scp_remote(user: str | None, host: str, path: str) -> bool:
    if not host or "/" in host or any(char.isspace() for char in host):
        return False
    if not path or any(char.isspace() for char in path):
        return False
    if user is not None:
        return True
    if len(host) <= 1:
        return False
    return "/" in path or path.endswith(".git")


def _strip_git_suffix(value: str) -> str:
    return value[:-4] if value.endswith(".git") and len(value) > 4 else value


def normalize_repo_key(remote_url_or_path: str) -> str:
    value = remote_url_or_path.strip()
    if not value:
        return ""
    remote_path: str | None = None
    if "://" in value:
        remote_path = urlparse(value).path
    else:
        match = _SCP_REMOTE.match(value)
        if match is not None and _is_scp_remote(
            match.group("user"), match.group("host"), match.group("path")
        ):
            remote_path = match.group("path")
    path_value = remote_path if remote_path is not None else value
    path_value = _strip_git_suffix(path_value.rstrip("/"))
    segments = [
        segment
        for segment in path_value.replace("\\", "/").split("/")
        if segment and segment != "."
    ]
    if not segments:
        return ""
    if remote_path is not None:
        return "/".join(segments[-2:]) if len(segments) >= 2 else segments[-1]
    if value.startswith(("/", "~", "./", "../")) or len(segments) >= 3:
        return segments[-1]
    return "/".join(segments[-2:]) if len(segments) >= 2 else segments[-1]


def repo_allowed(
    repo_key: str,
    include_repos: Collection[str] | None,
    exclude_repos: Collection[str] | None,
) -> bool:
    key = normalize_repo_key(repo_key) or repo_key
    if exclude_repos:
        excluded = {normalize_repo_key(item) or item for item in exclude_repos}
        if key in excluded:
            return False
    if include_repos:
        included = {normalize_repo_key(item) or item for item in include_repos}
        if key not in included:
            return False
    return True


def redact_text(text: str) -> str:
    value = _AUTH_SCHEME.sub(r"\1 [REDACTED]", text)
    value = _CREDENTIAL_ASSIGNMENT.sub(r"\1\2[REDACTED]", value)
    value = _API_TOKEN.sub("[REDACTED]", value)
    return _URL_CREDENTIALS.sub("://[REDACTED]@", value)


def _is_sensitive_key(key: str) -> bool:
    compact = re.sub(r"[^a-z0-9]", "", key.lower())
    if compact in _TOKEN_METRIC_KEYS:
        return False
    return any(phrase in compact for phrase in _SENSITIVE_KEY_PHRASES)


def _redact_sensitive_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return "[REDACTED]" if value else value
    if isinstance(value, Mapping):
        return {
            redact_text(key) if isinstance(key, str) else key: _redact_sensitive_value(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact_sensitive_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_sensitive_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return type(value)(_redact_sensitive_value(item) for item in value)
    if isinstance(value, (bool, int, float)):
        return "[REDACTED]" if value else value
    return "[REDACTED]" if value else value


def redact_obj(value: Any) -> Any:
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            new_key = redact_text(key) if isinstance(key, str) else key
            if isinstance(key, str) and _is_sensitive_key(key):
                redacted[new_key] = _redact_sensitive_value(item)
            else:
                redacted[new_key] = redact_obj(item)
        return redacted
    if isinstance(value, list):
        return [redact_obj(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_obj(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return type(value)(redact_obj(item) for item in value)
    return value


def bound_excerpt(text: str, limit: int = EXCERPT_LIMIT) -> str:
    return text[: max(0, limit)]
