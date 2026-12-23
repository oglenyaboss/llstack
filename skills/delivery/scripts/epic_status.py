#!/usr/bin/env python3
from __future__ import annotations

import argparse
import errno
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, cast

NODE_FIELDS = """
id number title state
repository { nameWithOwner }
labels(first: 100) {
  pageInfo { hasNextPage endCursor }
  nodes { name }
}
subIssuesSummary { total completed percentCompleted }
blockedBy(first: 100) {
  pageInfo { hasNextPage endCursor }
  nodes { number state repository { nameWithOwner } }
}
subIssues(first: 100) {
  pageInfo { hasNextPage endCursor }
  nodes { number title state repository { nameWithOwner } }
}
"""

PR_FIELDS = """
number title state isDraft headRefName baseRefName
closingIssuesReferences(first: 100) {
  pageInfo { hasNextPage endCursor }
  nodes { number repository { nameWithOwner } }
}
commits(last: 1) {
  nodes {
    commit {
      statusCheckRollup { state }
    }
  }
}
"""

GRAPHQL_QUERY = f"""
query($owner: String!, $repo: String!, $num: Int!) {{
  viewer {{ login }}
  repository(owner: $owner, name: $repo) {{
    issue(number: $num) {{
      id
      number title state url
      labels(first: 100) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ name }}
      }}
      subIssues(first: 100) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {NODE_FIELDS} }}
      }}
    }}
    pullRequests(first: 100, states: OPEN, orderBy: {{field: UPDATED_AT, direction: DESC}}) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ id {PR_FIELDS} }}
    }}
    mergedPullRequests: pullRequests(
      first: 100
      states: MERGED
      orderBy: {{field: UPDATED_AT, direction: DESC}}
    ) {{
      nodes {{
        number title state baseRefName headRefName
        closingIssuesReferences(first: 20) {{
          nodes {{ number repository {{ nameWithOwner }} }}
        }}
      }}
    }}
  }}
}}
"""

SUB_ISSUES_QUERY = f"""
query($owner: String!, $repo: String!, $num: Int!, $cursor: String!) {{
  repository(owner: $owner, name: $repo) {{
    issue(number: $num) {{
      subIssues(first: 100, after: $cursor) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {NODE_FIELDS} }}
      }}
    }}
  }}
}}
"""

PULL_REQUESTS_QUERY = f"""
query($owner: String!, $repo: String!, $cursor: String!) {{
  repository(owner: $owner, name: $repo) {{
    pullRequests(
      first: 100
      states: OPEN
      orderBy: {{field: UPDATED_AT, direction: DESC}}
      after: $cursor
    ) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{ id {PR_FIELDS} }}
    }}
  }}
}}
"""

NODE_SUBISSUES_QUERY = """
query($id: ID!, $cursor: String!) {
  node(id: $id) {
    ... on Issue {
      subIssues(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { number title state repository { nameWithOwner } }
      }
    }
  }
}
"""

NODE_BLOCKED_BY_QUERY = """
query($id: ID!, $cursor: String!) {
  node(id: $id) {
    ... on Issue {
      blockedBy(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { number state repository { nameWithOwner } }
      }
    }
  }
}
"""

NODE_LABELS_QUERY = """
query($id: ID!, $cursor: String!) {
  node(id: $id) {
    ... on Issue {
      labels(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { name }
      }
    }
  }
}
"""

PR_CLOSING_QUERY = """
query($id: ID!, $cursor: String!) {
  node(id: $id) {
    ... on PullRequest {
      closingIssuesReferences(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { number repository { nameWithOwner } }
      }
    }
  }
}
"""

_PROC_DIR = Path("/proc")
_SESSION_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]")
PIN_COMMENT_MUTATION = (
    "mutation($id: ID!) { pinIssueComment(input: { issueCommentId: $id }) { issueComment { id } } }"
)
IS_PINNED_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on IssueComment { isPinned }
  }
}
"""

TIMESTAMP_RE = re.compile(r"[ \t]*·[ \t]*\*обновлено [^*\n]+\*")
ISSUE_NUMBER_RE = re.compile(r"(?:^|(?<=[-_/ #]))(\d{1,6})(?=$|[-_/])")
_BRANCH_ID_SEP_RE = re.compile(r"^[-_/]+(?:(?:issue|task|sub|pr)[-_/ #]*)?$")
REPO_HTTPS_RE = re.compile(r"^https?://github\.com/([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")
REPO_SSH_RE = re.compile(r"^(?:ssh://)?git@github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$")
PREFIX_RE = re.compile(r"^([^·—:|/]{2,28}\s*(?:·|—|:|\||/)\s*)")

MERMAID_TRANSLATION = str.maketrans(
    {
        '"': "'",
        "\n": " ",
        "\r": " ",
        "\t": " ",
        "[": " ",
        "]": " ",
        "(": " ",
        ")": " ",
        "{": " ",
        "}": " ",
        "|": " ",
        "<": " ",
        ">": " ",
    }
)


class GitHubError(Exception):
    pass


@dataclass(frozen=True)
class LiveWorker:
    name: str
    state: str
    cwd: str = ""
    tool: str = ""
    last_tool: str = ""
    role: str = ""
    issue: str = ""
    epic: str = ""
    session: str = ""
    started_at: int | None = None


@dataclass(frozen=True)
class SyncResult:
    action: str
    comment_id: int
    body: str
    issue_numbers: frozenset[int] = frozenset()
    workers: tuple[LiveWorker, ...] = ()
    pinned: bool = False
    comment_url: str = ""


def _run_gh(args: list[str], *, input_text: str | None = None) -> str:
    try:
        completed = subprocess.run(
            ["gh", *args],
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as error:
        raise GitHubError(str(error)) from error
    if completed.returncode != 0:
        message = (
            completed.stderr.strip()
            or completed.stdout.strip()
            or f"gh exited with {completed.returncode}"
        )
        raise GitHubError(message)
    return completed.stdout


def _parse_json_object(raw: str, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as error:
        raise GitHubError(f"invalid {label}: {error}") from error
    if not isinstance(payload, dict):
        raise GitHubError(f"invalid {label}")
    return cast(dict[str, Any], payload)


def _run_graphql(
    query: str,
    variables: Mapping[str, Any],
    *,
    int_vars: Collection[str] = (),
) -> dict[str, Any]:
    args = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        flag = "-F" if key in int_vars else "-f"
        args.extend([flag, f"{key}={value}"])
    raw = _run_gh(args)
    payload = _parse_json_object(raw, "GraphQL response")
    errors = payload.get("errors")
    if errors:
        raise GitHubError(f"GraphQL error: {errors}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise GitHubError("missing GraphQL data")
    return cast(dict[str, Any], data)


def _page_info(connection: Mapping[str, Any]) -> Mapping[str, Any]:
    info = connection.get("pageInfo")
    return info if isinstance(info, Mapping) else {}


def _has_next_page(connection: Mapping[str, Any]) -> bool:
    return _page_info(connection).get("hasNextPage") is True


def _end_cursor(connection: Mapping[str, Any]) -> str:
    cursor = _page_info(connection).get("endCursor")
    return str(cursor) if cursor else ""


def _append_connection_page(connection: dict[str, Any], next_connection: Any) -> None:
    if not isinstance(next_connection, dict):
        raise GitHubError("incomplete GraphQL page")
    nodes = next_connection.get("nodes")
    page_info = next_connection.get("pageInfo")
    if not isinstance(nodes, list) or not isinstance(page_info, dict):
        raise GitHubError("incomplete GraphQL page")
    if any(item is None for item in nodes):
        raise GitHubError("incomplete GraphQL page")
    existing = connection.get("nodes")
    if not isinstance(existing, list):
        existing = []
        connection["nodes"] = existing
    existing.extend(nodes)
    connection["pageInfo"] = page_info


def _paginate_repository(repository: dict[str, Any], owner: str, repo: str, num: int) -> None:
    issue = repository.get("issue")
    if not isinstance(issue, dict):
        raise GitHubError(f"issue #{num} not found in {owner}/{repo}")
    issue_dict = cast(dict[str, Any], issue)

    sub_issues = issue_dict.get("subIssues")
    if isinstance(sub_issues, dict):
        while _has_next_page(sub_issues):
            cursor = _end_cursor(sub_issues)
            if not cursor:
                raise GitHubError("incomplete GraphQL page")
            data = _run_graphql(
                SUB_ISSUES_QUERY,
                {"owner": owner, "repo": repo, "num": num, "cursor": cursor},
                int_vars=("num",),
            )
            next_repo = data.get("repository")
            next_issue = next_repo.get("issue") if isinstance(next_repo, dict) else None
            next_conn = next_issue.get("subIssues") if isinstance(next_issue, dict) else None
            _append_connection_page(sub_issues, next_conn)

        issue_id = str(issue_dict.get("id") or "")
        _paginate_node_connection(issue_dict, "labels", NODE_LABELS_QUERY, issue_id)
        for raw_child in sub_issues.get("nodes", []):
            if not isinstance(raw_child, dict):
                continue
            child = cast(dict[str, Any], raw_child)
            child_id = str(child.get("id") or "")
            _paginate_node_connection(child, "subIssues", NODE_SUBISSUES_QUERY, child_id)
            _paginate_node_connection(child, "blockedBy", NODE_BLOCKED_BY_QUERY, child_id)
            _paginate_node_connection(child, "labels", NODE_LABELS_QUERY, child_id)

    pull_requests = repository.get("pullRequests")
    if isinstance(pull_requests, dict):
        while _has_next_page(pull_requests):
            cursor = _end_cursor(pull_requests)
            if not cursor:
                raise GitHubError("incomplete GraphQL page")
            data = _run_graphql(
                PULL_REQUESTS_QUERY,
                {"owner": owner, "repo": repo, "cursor": cursor},
            )
            next_repo = data.get("repository")
            next_conn = next_repo.get("pullRequests") if isinstance(next_repo, dict) else None
            _append_connection_page(pull_requests, next_conn)
        for raw_pr in pull_requests.get("nodes", []):
            if not isinstance(raw_pr, dict):
                continue
            pr = cast(dict[str, Any], raw_pr)
            pr_id = str(pr.get("id") or "")
            _paginate_node_connection(pr, "closingIssuesReferences", PR_CLOSING_QUERY, pr_id)


def _paginate_node_connection(node: dict[str, Any], field: str, query: str, node_id: str) -> None:
    connection = node.get(field)
    if not isinstance(connection, dict):
        return
    while _has_next_page(connection):
        cursor = _end_cursor(connection)
        if not cursor or not node_id:
            raise GitHubError("incomplete GraphQL page")
        data = _run_graphql(query, {"id": node_id, "cursor": cursor})
        raw_node = data.get("node")
        next_conn = raw_node.get(field) if isinstance(raw_node, dict) else None
        _append_connection_page(connection, next_conn)


class GitHubClient:
    def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
        data = _run_graphql(
            GRAPHQL_QUERY,
            {"owner": owner, "repo": repo, "num": num},
            int_vars=("num",),
        )
        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise GitHubError("missing repository in GraphQL data")
        repo_dict = cast(dict[str, Any], repository)
        issue = repo_dict.get("issue")
        if not isinstance(issue, dict):
            raise GitHubError(f"issue #{num} not found in {owner}/{repo}")
        if not isinstance(repo_dict.get("pullRequests"), dict):
            raise GitHubError(f"missing pullRequests for {owner}/{repo}#{num}")
        _paginate_repository(repo_dict, owner, repo, num)
        viewer = data.get("viewer")
        if isinstance(viewer, dict):
            repo_dict["viewer"] = viewer
        _validate_epic_data(repo_dict, owner, repo, num)
        return repo_dict

    def list_comments(self, owner: str, repo: str, num: int) -> list[dict[str, Any]]:
        raw = _run_gh(["api", "--paginate", f"repos/{owner}/{repo}/issues/{num}/comments"])
        return parse_paginated_json_arrays(raw)

    def create_comment(self, owner: str, repo: str, num: int, body: str) -> dict[str, Any]:
        raw = _run_gh(
            [
                "api",
                "--method",
                "POST",
                f"repos/{owner}/{repo}/issues/{num}/comments",
                "--input",
                "-",
            ],
            input_text=json.dumps({"body": body}),
        )
        return _parse_json_object(raw, "comment response")

    def update_comment(self, owner: str, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        raw = _run_gh(
            [
                "api",
                "--method",
                "PATCH",
                f"repos/{owner}/{repo}/issues/comments/{comment_id}",
                "--input",
                "-",
            ],
            input_text=json.dumps({"body": body}),
        )
        return _parse_json_object(raw, "comment response")

    def pin_comment(self, node_id: str) -> bool:
        payload = _parse_json_object(
            _run_gh(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={PIN_COMMENT_MUTATION}",
                    "-f",
                    f"id={node_id}",
                ]
            ),
            "GraphQL response",
        )
        errors = payload.get("errors")
        if errors:
            raise GitHubError(f"GraphQL error: {errors}")
        return True

    def is_comment_pinned(self, node_id: str) -> bool | None:
        payload = _parse_json_object(
            _run_gh(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={IS_PINNED_QUERY}",
                    "-f",
                    f"id={node_id}",
                ]
            ),
            "GraphQL response",
        )
        if payload.get("errors"):
            return None
        data = payload.get("data")
        if not isinstance(data, Mapping):
            return None
        node = data.get("node")
        if not isinstance(node, Mapping):
            return None
        value = node.get("isPinned")
        return value if isinstance(value, bool) else None

    def resolve_repo(self) -> str:
        raw = _run_gh(["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"])
        return raw.strip()


def parse_paginated_json_arrays(text: str) -> list[dict[str, Any]]:
    decoder = json.JSONDecoder()
    index = 0
    length = len(text)
    result: list[dict[str, Any]] = []
    while index < length:
        while index < length and text[index].isspace():
            index += 1
        if index >= length:
            break
        value, end = decoder.raw_decode(text, index)
        index = end
        if isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    result.append(cast(dict[str, Any], item))
        elif isinstance(value, dict):
            result.append(cast(dict[str, Any], value))
        else:
            raise ValueError("expected JSON array or object")
    return result


def normalize_for_diff(markdown: str) -> str:
    stripped = TIMESTAMP_RE.sub("", markdown)
    lines = [line.rstrip() for line in stripped.splitlines()]
    return "\n".join(lines).strip("\n")


def escape_mermaid_label(text: str) -> str:
    escaped = text.translate(MERMAID_TRANSLATION)
    return re.sub(r"\s+", " ", escaped).strip()


def escape_md_cell(text: str) -> str:
    collapsed = re.sub(r"[\r\n\t]+", " ", text)
    return collapsed.replace("|", "\\|")


def bar(done: int, total: int, width: int = 14) -> str:
    filled = round((done / total) * width) if total else 0
    return "█" * filled + "░" * (width - filled)


def ru_plural(n: int, one: str, few: str, many: str) -> str:
    n_abs = abs(n) % 100
    if 11 <= n_abs <= 19:
        return many
    last = n_abs % 10
    if last == 1:
        return one
    if 2 <= last <= 4:
        return few
    return many


def detect_common_prefix(titles: list[str]) -> str:
    if len(titles) < 3:
        return ""
    counts: dict[str, int] = {}
    for title in titles:
        match = PREFIX_RE.match(title.strip())
        if match:
            prefix = match.group(1)
            counts[prefix] = counts.get(prefix, 0) + 1
    if not counts:
        return ""
    best, count = max(counts.items(), key=lambda item: (item[1], len(item[0])))
    return best if count >= max(3, int(len(titles) * 0.6)) else ""


def clean_short(title: str, max_len: int = 26, strip_prefix: str = "") -> str:
    text = re.sub(r"^\[[^\]]+\]\s*", "", title.strip())
    if strip_prefix and text.startswith(strip_prefix):
        text = text[len(strip_prefix) :].strip()
    if len(text) <= max_len:
        return text
    cut = text[:max_len].rsplit(" ", 1)[0]
    return (cut if len(cut) >= 10 else text[: max_len - 1]) + "…"


def short_code(title: str, num: int) -> str:
    text = title.strip()
    for pattern in (
        r"^EF\s+([A-Z]+\d*)\b",
        r"(Wave\s+\d+[A-Z]?)\b",
        r"^([A-Z]\d+)\b",
    ):
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return f"#{num}"


def _as_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_optional_int(value: str) -> int | None:
    text = value.strip().lstrip("#")
    if text.isdigit():
        return int(text)
    return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def default_hd_cache() -> Path:
    cache = os.environ.get("XDG_CACHE_HOME")
    if cache:
        base = Path(cache)
    else:
        home = os.environ.get("HOME") or os.path.expanduser("~")
        base = Path(home) / ".cache"
    return base / "herdr-delegate"


def current_session_dir_name(env: Mapping[str, str] | None = None) -> str | None:
    source = os.environ if env is None else env
    hd_session = source.get("HD_SESSION", "")
    if hd_session:
        return f"s_{_SESSION_UNSAFE_RE.sub('_', hd_session)}"
    terminal = source.get("HC_TERMINAL_ID", "")
    if terminal:
        return f"hc_{_SESSION_UNSAFE_RE.sub('_', terminal)}"
    pane = source.get("HERDR_PANE_ID", "")
    if pane:
        return f"h1_{_SESSION_UNSAFE_RE.sub('_', pane)}"
    return None


def is_pid_alive(pid: int, expected_starttime: str | None) -> bool:
    if pid <= 0:
        return False
    proc_stat = _PROC_DIR / str(pid) / "stat"
    if proc_stat.exists():
        try:
            content = proc_stat.read_text(encoding="utf-8")
        except OSError:
            return False
        close = content.rfind(")")
        if close < 0:
            return False
        fields = content[close + 2 :].split()
        if len(fields) < 20:
            return False
        state = fields[0]
        if state in ("Z", "X"):
            return False
        return not (expected_starttime is not None and fields[19] != str(expected_starttime))
    if _PROC_DIR.is_dir():
        return False
    try:
        completed = subprocess.run(
            ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, "LC_ALL": "C"},
        )
    except OSError:
        if expected_starttime is not None:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    if completed.returncode != 0:
        return False
    line = completed.stdout.strip()
    if not line:
        return False
    parts = line.split(None, 1)
    if parts[0][:1] in ("Z", "X"):
        return False
    if expected_starttime is not None:
        actual = " ".join(parts[1].split()) if len(parts) > 1 else ""
        if actual != " ".join(expected_starttime.split()):
            return False
    return True


def resolve_repo_for_cwd(cwd: str) -> str | None:
    if not cwd:
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", cwd, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    url = completed.stdout.strip()
    for pattern in (REPO_HTTPS_RE, REPO_SSH_RE):
        match = pattern.match(url)
        if match:
            return f"{match.group(1)}/{match.group(2)}".lower()
    return None


def resolve_branch_for_cwd(cwd: str) -> str | None:
    if not cwd:
        return None
    try:
        completed = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode == 0:
        branch = completed.stdout.strip()
        if branch and branch != "HEAD":
            return branch
    name = Path(cwd).name
    return name or None


def _read_sidecar(session_dir: Path, name: str, suffix: str) -> str | None:
    path = session_dir / f"{name}.{suffix}"
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return None
    return text or None


def _normalize_numeric_token(raw: str | None) -> str | None:
    if raw is None:
        return None
    text = raw.strip().lstrip("#")
    if not text:
        return None
    if text.isdigit():
        return str(int(text))
    return text


def discover_live_workers(
    owner: str,
    repo: str,
    epic_num: int,
    epic_issue_set: Collection[int] | None = None,
    *,
    hd_cache: Path | None = None,
    session_filter: str | None = None,
    is_pid_alive_fn: Callable[[int, str | None], bool] | None = None,
    resolve_repo_fn: Callable[[str], str | None] | None = None,
    resolve_branch_fn: Callable[[str], str | None] | None = None,
) -> list[LiveWorker]:
    cache = hd_cache if hd_cache is not None else default_hd_cache()
    issue_set = set(epic_issue_set) if epic_issue_set is not None else {epic_num}
    pid_check = is_pid_alive_fn if is_pid_alive_fn is not None else is_pid_alive
    repo_lookup = resolve_repo_fn if resolve_repo_fn is not None else resolve_repo_for_cwd
    branch_lookup = resolve_branch_fn if resolve_branch_fn is not None else resolve_branch_for_cwd
    target_repo = f"{owner}/{repo}".lower()
    epic_key = str(epic_num)
    sessions_root = cache / "sessions"
    if not sessions_root.is_dir():
        return []
    if session_filter is not None:
        session_dir = sessions_root / session_filter
        if not session_dir.is_dir():
            return []
        meta_paths = sorted(session_dir.glob("*.meta.json"))
    else:
        meta_paths = sorted(sessions_root.glob("*/*.meta.json"))

    workers: list[LiveWorker] = []
    for meta_path in meta_paths:
        session_dir = meta_path.parent
        name = meta_path.name[: -len(".meta.json")]
        try:
            raw_meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        if not isinstance(raw_meta, dict):
            continue
        meta = cast(dict[str, Any], raw_meta)
        state = str(meta.get("state", ""))
        if state not in ("working", "blocked_ui"):
            continue

        pi_pid = _positive_int(meta.get("pi_pid"))
        holder_pid = _positive_int(meta.get("holder_pid"))
        pi_alive = pi_pid is not None and pid_check(
            pi_pid, _as_optional_str(meta.get("pi_starttime"))
        )
        holder_alive = holder_pid is not None and pid_check(
            holder_pid, _as_optional_str(meta.get("holder_starttime"))
        )
        if not (pi_alive or holder_alive):
            continue

        cwd_sidecar = _read_sidecar(session_dir, name, "cwd")
        cwd = str(meta.get("cwd") or "") or cwd_sidecar or ""
        role = _read_sidecar(session_dir, name, "role") or str(meta.get("role") or "")
        turn_start_raw = _read_sidecar(session_dir, name, "turn-start")
        started_at: int | None = None
        if turn_start_raw is not None:
            parsed_start = _parse_optional_int(turn_start_raw)
            if parsed_start is not None and parsed_start > 0:
                started_at = parsed_start
        epic_sidecar = _read_sidecar(session_dir, name, "epic")
        issue_sidecar = _read_sidecar(session_dir, name, "issue")
        explicit_epic_raw = (
            epic_sidecar if epic_sidecar is not None else _as_optional_str(meta.get("epic"))
        )
        explicit_issue_raw = (
            issue_sidecar if issue_sidecar is not None else _as_optional_str(meta.get("issue"))
        )
        explicit_epic = _normalize_numeric_token(explicit_epic_raw)
        explicit_issue = _normalize_numeric_token(explicit_issue_raw)

        if explicit_epic is not None and explicit_epic != epic_key:
            continue

        resolved_repo = repo_lookup(cwd) if cwd else None
        worker_repo = resolved_repo.lower() if resolved_repo else None
        if worker_repo is None or worker_repo != target_repo:
            continue

        linked_issue = ""
        linked = explicit_epic == epic_key
        if explicit_issue is not None:
            if explicit_issue.isdigit() and int(explicit_issue) in issue_set:
                linked = True
                linked_issue = str(int(explicit_issue))
            elif explicit_epic != epic_key:
                linked = False
        else:
            branch = branch_lookup(cwd) if cwd else None
            basename = Path(cwd).name if cwd else ""
            for candidate in (branch or "", basename):
                found = False
                for number in _extract_branch_issue_numbers(candidate, epic_num=epic_num):
                    if number in issue_set:
                        linked = True
                        linked_issue = str(number)
                        found = True
                        break
                if found:
                    break
        if not linked:
            continue

        workers.append(
            LiveWorker(
                name=name,
                state=state,
                cwd=cwd,
                tool=str(meta.get("tool") or ""),
                last_tool=str(meta.get("last_tool") or ""),
                role=role,
                issue=linked_issue,
                epic=explicit_epic or "",
                session=session_dir.name,
                started_at=started_at,
            )
        )
    return workers


def _require_conn_nodes(
    parent: Mapping[str, Any], field: str, *, required: bool = True
) -> list[dict[str, Any]]:
    if field not in parent:
        return []
    connection = parent[field]
    if connection is None:
        raise GitHubError(f"incomplete GraphQL payload: {field} is null")
    if not isinstance(connection, Mapping):
        raise GitHubError(f"incomplete GraphQL payload: {field} is invalid")
    if "nodes" not in connection:
        if not required:
            return []
        raise GitHubError(f"incomplete GraphQL payload: {field} is null")
    nodes = connection["nodes"]
    if nodes is None:
        raise GitHubError(f"incomplete GraphQL payload: {field} is null")
    if not isinstance(nodes, list):
        raise GitHubError(f"incomplete GraphQL payload: {field} is invalid")
    result: list[dict[str, Any]] = []
    for item in nodes:
        if item is None:
            raise GitHubError(f"incomplete GraphQL payload: {field} is null")
        if not isinstance(item, Mapping):
            raise GitHubError(f"incomplete GraphQL payload: {field} is invalid")
        result.append(dict(item))
    return result


def _require_summary(parent: Mapping[str, Any], field: str) -> Mapping[str, Any]:
    if field not in parent:
        return {"total": 0, "completed": 0, "percentCompleted": 0}
    summary = parent[field]
    if summary is None:
        raise GitHubError(f"incomplete GraphQL payload: {field} is null")
    if not isinstance(summary, Mapping):
        raise GitHubError(f"incomplete GraphQL payload: {field} is invalid")
    return summary


def _collect_issue_numbers(
    issue: Mapping[str, Any], epic_num: int, target_repo: str
) -> frozenset[int]:
    numbers = {epic_num}
    for raw in _require_conn_nodes(issue, "subIssues"):
        raw_repo = _repo_name(raw, target_repo)
        if raw_repo == target_repo:
            numbers.add(int(raw["number"]))
        for leaf in _require_conn_nodes(raw, "subIssues", required=False):
            leaf_repo = _repo_name(leaf, raw_repo)
            if leaf_repo == target_repo:
                numbers.add(int(leaf["number"]))
    return frozenset(numbers)


def _repo_name(raw: Mapping[str, Any], default_repo: str) -> str:
    repository = raw.get("repository")
    if isinstance(repository, Mapping):
        name = repository.get("nameWithOwner")
        if isinstance(name, str) and name.strip():
            return name.strip().lower()
    return default_repo


def _display_ref(repo: str, num: int, local_repo: str) -> str:
    return f"#{num}" if repo == local_repo else f"{repo}#{num}"


def _extract_branch_issue_numbers(branch: str, *, epic_num: int) -> tuple[int, ...]:
    matches = list(ISSUE_NUMBER_RE.finditer(branch))
    if not matches:
        return ()
    idx = 0
    if int(matches[0].group(1)) == epic_num and len(matches) > 1:
        gap = branch[matches[0].end() : matches[1].start()]
        if _BRANCH_ID_SEP_RE.match(gap):
            idx = 1
        else:
            return (int(matches[0].group(1)),)
    result: list[int] = [int(matches[idx].group(1))]
    previous = matches[idx]
    for match in matches[idx + 1 :]:
        gap = branch[previous.end() : match.start()]
        if not _BRANCH_ID_SEP_RE.match(gap):
            break
        number = int(match.group(1))
        if number not in result:
            result.append(number)
        previous = match
    return tuple(result)


def _pr_target_issues(
    pr: Mapping[str, Any], *, local_repo: str, epic_num: int
) -> set[tuple[str, int]]:
    targets: set[tuple[str, int]] = set()
    closing = _require_conn_nodes(pr, "closingIssuesReferences", required=False)
    if closing:
        for ref in closing:
            targets.add((_repo_name(ref, local_repo), int(ref["number"])))
    else:
        head = str(pr.get("headRefName") or "")
        for number in _extract_branch_issue_numbers(head, epic_num=epic_num):
            targets.add((local_repo, number))
    return targets


def render_epic_markdown(
    owner: str,
    repo: str,
    epic_num: int,
    data: Mapping[str, Any],
    workers: Sequence[LiveWorker] = (),
) -> str:
    local_repo = f"{owner}/{repo}".lower()
    issue = data["issue"]
    open_prs = data["pullRequests"]["nodes"]

    nodes: dict[tuple[str, int], dict[str, Any]] = {}
    order: list[tuple[str, int]] = []
    for raw in _require_conn_nodes(issue, "subIssues"):
        raw_repo = _repo_name(raw, local_repo)
        num = int(raw["number"])
        key = (raw_repo, num)
        leaves = [
            {
                "repo": _repo_name(leaf, raw_repo),
                "num": int(leaf["number"]),
                "state": str(leaf["state"]),
            }
            for leaf in _require_conn_nodes(raw, "subIssues", required=False)
        ]
        blocked_by = [
            {
                "repo": _repo_name(blocker, raw_repo),
                "num": int(blocker["number"]),
                "state": str(blocker["state"]),
            }
            for blocker in _require_conn_nodes(raw, "blockedBy")
        ]
        summary = _require_summary(raw, "subIssuesSummary")
        node: dict[str, Any] = {
            "key": key,
            "repo": raw_repo,
            "num": num,
            "title": str(raw["title"]),
            "code": short_code(str(raw["title"]), num),
            "state": str(raw["state"]),
            "labels": [str(label["name"]) for label in _require_conn_nodes(raw, "labels")],
            "sub_done": int(summary["completed"]),
            "sub_total": int(summary["total"]),
            "leaves": leaves,
            "blocked_by": blocked_by,
            "blocks": [],
            "id": f"N{len(order) + 1}",
        }
        nodes[key] = node
        order.append(key)

    for key in order:
        node = nodes[key]
        for blocker in node["blocked_by"]:
            bkey = (blocker["repo"], blocker["num"])
            if bkey in nodes:
                nodes[bkey]["blocks"].append(key)

    leaf_to_parent: dict[tuple[str, int], tuple[str, int]] = {}
    for key in order:
        node = nodes[key]
        leaf_to_parent[key] = key
        for leaf_node in node["leaves"]:
            leaf_to_parent[(leaf_node["repo"], leaf_node["num"])] = key

    prs_by_node: dict[tuple[str, int], list[dict[str, Any]]] = {}
    open_prs_by_target: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for pr in open_prs:
        for target in _pr_target_issues(pr, local_repo=local_repo, epic_num=epic_num):
            parent = leaf_to_parent.get(target)
            if parent is None:
                continue
            open_prs_by_target.setdefault(target, []).append(pr)
            prs_by_node.setdefault(parent, []).append(pr)

    merged_prs = _require_conn_nodes(data, "mergedPullRequests", required=False)
    merged_prs_by_node: dict[tuple[str, int], list[dict[str, Any]]] = {}
    merged_prs_by_target: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for pr in merged_prs:
        if not str(pr.get("baseRefName") or "").startswith("epic/"):
            continue
        for target in _pr_target_issues(pr, local_repo=local_repo, epic_num=epic_num):
            parent = leaf_to_parent.get(target)
            if parent is None:
                continue
            exact = merged_prs_by_target.setdefault(target, [])
            if all(int(item["number"]) != int(pr["number"]) for item in exact):
                exact.append(pr)
            linked = merged_prs_by_node.setdefault(parent, [])
            if all(int(item["number"]) != int(pr["number"]) for item in linked):
                linked.append(pr)

    workers_by_node: dict[tuple[str, int], list[LiveWorker]] = {}
    workers_by_target: dict[tuple[str, int], list[LiveWorker]] = {}
    for worker in workers:
        issue_num = _parse_optional_int(worker.issue)
        if issue_num is not None:
            target = (local_repo, issue_num)
            parent = leaf_to_parent.get(target)
            if parent is not None:
                workers_by_target.setdefault(target, []).append(worker)
                workers_by_node.setdefault(parent, []).append(worker)

    in_branch_keys: set[tuple[str, int]] = set()
    in_branch_prs: dict[tuple[str, int], dict[str, Any]] = {}
    in_branch_leaves: dict[tuple[str, int], dict[str, Any]] = {}
    for key in order:
        node = nodes[key]
        if node["state"] != "OPEN":
            continue
        if node["sub_total"] > 0:
            for leaf_node in node["leaves"]:
                leaf_key = (leaf_node["repo"], leaf_node["num"])
                if leaf_node["state"] != "OPEN":
                    continue
                merged = merged_prs_by_target.get(leaf_key, [])
                if (
                    not merged
                    or open_prs_by_target.get(leaf_key)
                    or workers_by_target.get(leaf_key)
                ):
                    continue
                in_branch_leaves[leaf_key] = max(merged, key=lambda item: int(item["number"]))
        else:
            merged = merged_prs_by_node.get(key, [])
            if not merged or prs_by_node.get(key) or workers_by_node.get(key):
                continue
            in_branch_keys.add(key)
            in_branch_prs[key] = max(merged, key=lambda item: int(item["number"]))

    for key in order:
        node = nodes[key]
        if node["state"] == "OPEN" and node["sub_total"] > 0:
            node_in_branch_count = min(
                max(0, node["sub_total"] - node["sub_done"]),
                sum(
                    1
                    for item in node["leaves"]
                    if item["state"] == "OPEN" and (item["repo"], item["num"]) in in_branch_leaves
                ),
            )
        else:
            node_in_branch_count = 0
        node["in_branch_count"] = node_in_branch_count
        node["effective_sub_done"] = node["sub_done"] + node_in_branch_count
        if (
            node["state"] == "OPEN"
            and node["sub_total"] > 0
            and node_in_branch_count > 0
            and node["effective_sub_done"] == node["sub_total"]
            and not prs_by_node.get(key)
            and not workers_by_node.get(key)
        ):
            leaf_prs = [
                in_branch_leaves[(item["repo"], item["num"])]
                for item in node["leaves"]
                if (item["repo"], item["num"]) in in_branch_leaves
            ]
            if leaf_prs:
                in_branch_keys.add(key)
                in_branch_prs[key] = max(leaf_prs, key=lambda item: int(item["number"]))

    wave_memo: dict[tuple[str, int], int] = {}

    def get_wave(key: tuple[str, int], seen: set[tuple[str, int]]) -> int:
        if key in wave_memo:
            return wave_memo[key]
        if key in seen:
            return 0
        seen.add(key)
        best = 0
        for blocker in nodes[key]["blocked_by"]:
            bkey = (blocker["repo"], blocker["num"])
            if bkey in nodes:
                best = max(best, get_wave(bkey, seen) + 1)
        wave_memo[key] = best
        return best

    for key in order:
        nodes[key]["wave"] = get_wave(key, set())

    top_total = len(nodes)
    top_done = sum(1 for node in nodes.values() if node["state"] == "CLOSED")
    has_nested = any(node["sub_total"] > 0 for node in nodes.values())
    task_total = sum(int(node["sub_total"]) or 1 for node in nodes.values())
    task_done = sum(
        int(node["sub_done"]) if node["sub_total"] else (1 if node["state"] == "CLOSED" else 0)
        for node in nodes.values()
    )
    in_branch_count = sum(
        (1 if key in in_branch_keys else 0)
        if node["sub_total"] == 0
        else int(node["in_branch_count"])
        for key, node in nodes.items()
    )
    done_or_branch = (task_done if has_nested else top_done) + in_branch_count
    task_pct = round(100 * done_or_branch / task_total) if task_total else 0
    open_set = {key for key, node in nodes.items() if node["state"] == "OPEN"}
    common_pref = detect_common_prefix([str(node["title"]) for node in nodes.values()])

    status_of: dict[tuple[str, int], str] = {}
    anomalies: list[dict[str, Any]] = []
    active_rows: list[tuple[int, int, dict[str, Any], str, str, str]] = []
    for key in order:
        node = nodes[key]
        if node["state"] == "CLOSED":
            status_of[key] = "done"
            continue
        open_internal = [
            (blocker["repo"], blocker["num"])
            for blocker in node["blocked_by"]
            if (blocker["repo"], blocker["num"]) in open_set
            and (blocker["repo"], blocker["num"]) not in in_branch_keys
        ]
        open_external = [
            (blocker["repo"], blocker["num"])
            for blocker in node["blocked_by"]
            if (blocker["repo"], blocker["num"]) not in nodes
            and blocker["state"] == "OPEN"
            and (blocker["repo"], blocker["num"]) not in in_branch_leaves
        ]
        open_leaves = [
            leaf_node
            for leaf_node in node["leaves"]
            if leaf_node["state"] == "OPEN"
            and (leaf_node["repo"], leaf_node["num"]) not in in_branch_leaves
        ]
        linked_prs = prs_by_node.get(key, [])
        linked_workers = workers_by_node.get(key, [])

        if node["sub_total"] > 0 and node["sub_done"] == node["sub_total"]:
            anomalies.append(node)
            if not open_internal and not open_external:
                status_of[key] = "ready_close"
                active_rows.append(
                    (
                        4,
                        100,
                        node,
                        "пора закрыть",
                        f"`{node['sub_done']}/{node['sub_total']}` · **100%**",
                        "все подзадачи закрыты, блок OPEN",
                    )
                )
                continue
            if not linked_prs and not linked_workers:
                status_of[key] = "blocked"
                continue

        if key in in_branch_keys:
            merged_pr = in_branch_prs[key]
            status_of[key] = "ready_close"
            active_rows.append(
                (
                    0,
                    0,
                    node,
                    "в ветке",
                    "**в ветке**",
                    f"PR #{merged_pr['number']} → {merged_pr['baseRefName']}",
                )
            )
            continue

        if linked_prs:
            unique_prs = sorted(
                {int(pr["number"]): pr for pr in linked_prs}.values(),
                key=lambda item: int(item["number"]),
            )
            ci_entries: list[tuple[dict[str, Any], str | None]] = []
            all_green = True
            for pr in unique_prs:
                ci = None
                commit_nodes = _require_conn_nodes(pr, "commits", required=False)
                if commit_nodes:
                    commit_entry = commit_nodes[0].get("commit")
                    if commit_entry is None:
                        raise GitHubError("incomplete GraphQL payload: commit is null")
                    if not isinstance(commit_entry, Mapping):
                        raise GitHubError("incomplete GraphQL payload: commit is invalid")
                    rollup = commit_entry.get("statusCheckRollup")
                    if isinstance(rollup, Mapping):
                        ci = rollup.get("state")
                ci_entries.append((pr, ci))
                if ci != "SUCCESS" or pr.get("isDraft", False):
                    all_green = False
            if all_green:
                pct, stage = 90, "PR зелёный"
            else:
                pct, stage = 75, "PR открыт"
            status_of[key] = "in_progress"
            prog = f"**~{pct}%**"
            note_parts = []
            for index, (pr, ci) in enumerate(ci_entries):
                prefix = f"PR #{pr['number']}" if index == 0 else f"#{pr['number']}"
                note_parts.append(f"{prefix} ({ci or 'checks'})")
            note = ", ".join(note_parts)
            active_rows.append((3, pct, node, stage, prog, note))
        elif linked_workers:
            worker = linked_workers[0]
            status_of[key] = "in_progress"
            stage = "агент работает"
            tool = worker.last_tool or worker.tool or worker.state
            prog = "**в работе**"
            if worker.started_at is not None:
                started = datetime.fromtimestamp(worker.started_at).astimezone().strftime("%H:%M")
                prog = f"**в работе** (с {started})"
            note = f"{worker.name} ({tool})"
            active_rows.append((3, 0, node, stage, prog, note))
        elif open_internal or open_external:
            status_of[key] = "blocked"
        elif node["sub_total"] > 0 and node["effective_sub_done"] > 0:
            pct = round(100 * node["effective_sub_done"] / node["sub_total"])
            status_of[key] = "in_progress"
            stage = "в работе"
            remaining = ", ".join(
                _display_ref(item["repo"], item["num"], local_repo) for item in open_leaves[:3]
            )
            if len(open_leaves) > 3:
                remaining += f" +{len(open_leaves) - 3}"
            prog = f"`{node['effective_sub_done']}/{node['sub_total']}` · **{pct}%**"
            note = f"осталось: {remaining}"
            active_rows.append((3, pct, node, stage, prog, note))
        elif "needs-info" in node["labels"] or "ready-for-human" in node["labels"]:
            status_of[key] = "human"
            stage = "ждёт человека"
            labels = ", ".join(
                f"`{label}`"
                for label in node["labels"]
                if label in ("needs-info", "ready-for-human", "rework")
            )
            prog = "**0%**"
            note = labels or "—"
            active_rows.append((2, 0, node, stage, prog, note))
        else:
            status_of[key] = "ready"
            stage = "можно брать"
            unblocks = [
                blocked
                for blocked in node["blocks"]
                if blocked in open_set and blocked not in in_branch_keys
            ]
            if unblocks:
                names = ", ".join(
                    _display_ref(blocked[0], blocked[1], local_repo) for blocked in unblocks[:3]
                )
                if len(unblocks) > 3:
                    names += f" +{len(unblocks) - 3}"
                note = f"разблокирует {names}"
            else:
                note = "—"
            prog = f"`0/{node['sub_total']}` · **0%**" if node["sub_total"] else "**0%**"
            active_rows.append((1, 0, node, stage, prog, note))

    active_rows.sort(
        key=lambda row: (
            -row[0],
            -row[1],
            int(row[2]["wave"]),
            str(row[2]["repo"]),
            int(row[2]["num"]),
        )
    )
    parent_all_done = top_total > 0 and top_done == top_total and str(issue["state"]) == "OPEN"

    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z")
    marker = f"<!-- llstack-status:v1 repo={owner.lower()}/{repo.lower()} epic={epic_num} -->"

    lines = [
        marker,
        f"### Статус эпика #{epic_num} — {issue['title']}",
        "",
    ]
    branch_suffix = f", в ветке: {in_branch_count}" if in_branch_count > 0 else ""
    if has_nested:
        lines.append(
            f"`{bar(done_or_branch, task_total)}` **{done_or_branch} из {task_total} конечных "
            f"подзадач ({task_pct}%{branch_suffix})** · закрыто **{top_done}/{top_total}** "
            f"блоков · *обновлено {now_str}*"
        )
    else:
        lines.append(
            f"`{bar(done_or_branch, top_total)}` **{done_or_branch} из {top_total} задач "
            f"({task_pct}%{branch_suffix})** · *обновлено {now_str}*"
        )
    lines.append("")

    if parent_all_done or anomalies:
        lines.append("> [!WARNING]")
        if parent_all_done:
            lines.append(
                f"> Все `{top_done}/{top_total}` дочерних задач закрыты, но сам эпик "
                f"**#{epic_num}** всё ещё `OPEN` — пора провести финальную приёмку и закрыть."
            )
        for anomaly in anomalies:
            blocks = ", ".join(
                _display_ref(blocked[0], blocked[1], local_repo)
                for blocked in anomaly["blocks"]
                if blocked in open_set and blocked not in in_branch_keys
            )
            extra = f" (держит {blocks})" if blocks else ""
            anomaly_ref = _display_ref(anomaly["repo"], anomaly["num"], local_repo)
            lines.append(
                f"> **{anomaly_ref}** — все `{anomaly['sub_done']}/{anomaly['sub_total']}` "
                f"подзадач закрыты, но блок ещё `OPEN`{extra}."
            )
        lines.append("")

    internal_edges: list[tuple[tuple[str, int], tuple[str, int]]] = []
    for key in order:
        for blocker in nodes[key]["blocked_by"]:
            bkey = (blocker["repo"], blocker["num"])
            if bkey in nodes:
                internal_edges.append((bkey, key))
    ext_by_target: dict[tuple[str, int], list[tuple[str, int]]] = {}
    for key in order:
        node = nodes[key]
        if node["state"] != "OPEN":
            continue
        exts = [
            (blocker["repo"], blocker["num"])
            for blocker in node["blocked_by"]
            if (blocker["repo"], blocker["num"]) not in nodes
            and blocker["state"] == "OPEN"
            and (blocker["repo"], blocker["num"]) not in in_branch_leaves
        ]
        if exts:
            ext_by_target[key] = exts
    edge_count = len(internal_edges) + len(ext_by_target)
    has_blockers = any(node["blocked_by"] for node in nodes.values())

    if edge_count > 0 or has_blockers:
        compact_done = top_total > 18
        task_word = ru_plural(top_total, "задача", "задачи", "задач")
        lines.append(f"#### Граф эпика ({top_total} {task_word})")
        lines.append("")
        lines.append("```mermaid")
        lines.append("flowchart LR")
        lines.append("  classDef done fill:#0d2818,stroke:#166534,color:#86efac")
        lines.append(
            "  classDef readyClose fill:#14532d,stroke:#4ade80,color:#f0fdf4,stroke-width:3px"
        )
        lines.append(
            "  classDef inProgress fill:#78350f,stroke:#f59e0b,color:#fffbeb,stroke-width:3px"
        )
        lines.append("  classDef ready fill:#0c4a6e,stroke:#38bdf8,color:#f0f9ff,stroke-width:3px")
        lines.append("  classDef human fill:#4c1d95,stroke:#c084fc,color:#faf5ff,stroke-width:3px")
        lines.append("  classDef blocked fill:#1e293b,stroke:#64748b,color:#cbd5e1")
        lines.append(
            "  classDef ext fill:#3f1d2e,stroke:#f43f5e,color:#ffe4e6,stroke-dasharray: 4 3"
        )
        lines.append("")

        for key in order:
            node = nodes[key]
            display = _display_ref(node["repo"], node["num"], local_repo)
            if node["state"] == "CLOSED" and compact_done:
                label = f"✓ {escape_mermaid_label(str(node['code']))}"
            elif node["state"] == "CLOSED":
                short = escape_mermaid_label(clean_short(str(node["title"]), 24, common_pref))
                label = f"✓ {display}<br/>{short}"
            else:
                progress = (
                    f" · {node['effective_sub_done']}/{node['sub_total']}"
                    if node["sub_total"]
                    else ""
                )
                short = escape_mermaid_label(clean_short(str(node["title"]), 24, common_pref))
                label = f"{display}{progress}<br/>{short}"
            lines.append(f'  {node["id"]}["{label}"]')

        ext_ids: dict[tuple[str, int], str] = {}
        for index, target in enumerate(ext_by_target):
            ext_id = f"EXT{index + 1}"
            ext_ids[target] = ext_id
            exts = ext_by_target[target]
            blocker_word = ru_plural(
                len(exts), "внешн. блокер", "внешн. блокера", "внешн. блокеров"
            )
            lines.append(f'  {ext_id}["{len(exts)} {blocker_word}"]')

        lines.append("")
        for bkey, key in internal_edges:
            lines.append(f"  {nodes[bkey]['id']} --> {nodes[key]['id']}")
        for target in ext_by_target:
            lines.append(f"  {ext_ids[target]} -.-> {nodes[target]['id']}")

        lines.append("")
        for status_key, class_name in (
            ("done", "done"),
            ("ready_close", "readyClose"),
            ("in_progress", "inProgress"),
            ("ready", "ready"),
            ("human", "human"),
            ("blocked", "blocked"),
        ):
            ids = [nodes[key]["id"] for key in order if status_of[key] == status_key]
            if ids:
                lines.append(f"  class {','.join(ids)} {class_name}")
        if ext_by_target:
            lines.append(f"  class {','.join(ext_ids.values())} ext")
        lines.append("```")
        lines.append(
            "<sub>🟢 закрыта · 💚 готово / в ветке · 🟠 в работе · 🔵 можно брать · "
            "🟣 ждёт человека · ⬜ ждёт блокеров</sub>"
        )
        lines.append("")

    def render_active_row(row: tuple[int, int, dict[str, Any], str, str, str]) -> str:
        _, _, node, stage, prog, note = row
        short = escape_md_cell(clean_short(str(node["title"]), 42, common_pref))
        display = escape_md_cell(_display_ref(node["repo"], node["num"], local_repo))
        return (
            f"| {display} — {short} | `{escape_md_cell(stage)}` | "
            f"{escape_md_cell(prog)} | {escape_md_cell(note)} |"
        )

    if active_rows:
        lines.append("#### Активный фронт (свободно или в работе)")
        lines.append("| Задача | Стадия | Готово | Детали |")
        lines.append("|---|---|---|---|")
        for row in active_rows[:12]:
            lines.append(render_active_row(row))
        if len(active_rows) > 12:
            hidden = active_rows[12:]
            lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>Ещё {len(hidden)} задач активного фронта</summary>")
            lines.append("")
            lines.append("| Задача | Стадия | Готово | Детали |")
            lines.append("|---|---|---|---|")
            for row in hidden:
                lines.append(render_active_row(row))
            lines.append("")
            lines.append("</details>")
        lines.append("")

    if workers:
        lines.append("#### Сейчас работают (hd)")
        lines.append("| Агент | Задача | Статус | Действие |")
        lines.append("|---|---|---|---|")
        for worker in workers:
            task = f"#{worker.issue.lstrip('#')}" if worker.issue.strip() else "—"
            agent = f"{worker.name} ({worker.role})" if worker.role else worker.name
            action = worker.last_tool or worker.tool or "—"
            status_text = worker.state
            if worker.started_at is not None:
                started = datetime.fromtimestamp(worker.started_at).astimezone().strftime("%H:%M")
                status_text = f"{worker.state} (с {started})"
            lines.append(
                f"| {escape_md_cell(agent)} | {escape_md_cell(task)} | "
                f"`{escape_md_cell(status_text)}` | `{escape_md_cell(action)}` |"
            )
        lines.append("")

    waves: dict[int, list[dict[str, Any]]] = {}
    for key in order:
        waves.setdefault(int(nodes[key]["wave"]), []).append(nodes[key])

    if len(waves) > 1:
        wave_word = ru_plural(len(waves), "волна", "волны", "волн")
        lines.append("<details>")
        lines.append(
            f"<summary>Разбивка по автоматическим волнам ({len(waves)} {wave_word} из "
            "blockedBy)</summary>"
        )
        lines.append("")
        lines.append("| Волна | Задачи | Прогресс |")
        lines.append("|---|---|---|")
        for wave in sorted(waves):
            wave_nodes = waves[wave]
            wave_done = sum(
                1
                for item in wave_nodes
                if item["state"] == "CLOSED" or (item["repo"], item["num"]) in in_branch_keys
            )
            wave_total = len(wave_nodes)
            wave_pct = round(100 * wave_done / wave_total) if wave_total else 0
            mark = "✅" if wave_done == wave_total else "🔄"
            nums = ", ".join(
                _display_ref(item["repo"], item["num"], local_repo) for item in wave_nodes[:6]
            )
            if len(wave_nodes) > 6:
                nums += f" +{len(wave_nodes) - 6}"
            lines.append(
                f"| {mark} **Волна {wave}** | `{wave_done}/{wave_total}` "
                f"({escape_md_cell(nums)}) | `{bar(wave_done, wave_total, 8)}` {wave_pct}% |"
            )
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if edge_count == 0 and not has_blockers:
        lines.append("_Зависимостей blockedBy между задачами этого эпика нет._")

    return "\n".join(lines)


def _comment_id(comment: Mapping[str, Any]) -> int:
    value = comment.get("id", 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _validate_epic_data(data: Mapping[str, Any], owner: str, repo: str, epic_num: int) -> None:
    issue = data.get("issue")
    if not isinstance(issue, Mapping):
        raise GitHubError(f"issue #{epic_num} not found in {owner}/{repo}")
    if not isinstance(data.get("pullRequests"), Mapping):
        raise GitHubError(f"missing pullRequests for {owner}/{repo}#{epic_num}")
    for pr in _require_conn_nodes(data, "mergedPullRequests"):
        number = pr.get("number")
        if not isinstance(number, int) or isinstance(number, bool):
            raise GitHubError("incomplete GraphQL payload: mergedPullRequests.number is invalid")
        base_ref = pr.get("baseRefName")
        if not isinstance(base_ref, str):
            raise GitHubError(
                "incomplete GraphQL payload: mergedPullRequests.baseRefName is invalid"
            )
        head_ref = pr.get("headRefName")
        if not isinstance(head_ref, str):
            raise GitHubError(
                "incomplete GraphQL payload: mergedPullRequests.headRefName is invalid"
            )
        if "closingIssuesReferences" not in pr:
            raise GitHubError("incomplete GraphQL payload: closingIssuesReferences is missing")
        for ref in _require_conn_nodes(pr, "closingIssuesReferences", required=True):
            ref_number = ref.get("number")
            if not isinstance(ref_number, int) or isinstance(ref_number, bool):
                raise GitHubError(
                    "incomplete GraphQL payload: closingIssuesReferences.number is invalid"
                )
            if (
                "repository" in ref
                and ref["repository"] is not None
                and not isinstance(ref["repository"], Mapping)
            ):
                raise GitHubError(
                    "incomplete GraphQL payload: closingIssuesReferences.repository is invalid"
                )
    _require_conn_nodes(issue, "labels")
    for child in _require_conn_nodes(issue, "subIssues"):
        _require_conn_nodes(child, "labels")
        _require_conn_nodes(child, "blockedBy")
        _require_summary(child, "subIssuesSummary")
        for leaf in _require_conn_nodes(child, "subIssues", required=False):
            _require_conn_nodes(leaf, "subIssues", required=False)
    for pr in _require_conn_nodes(data, "pullRequests"):
        _require_conn_nodes(pr, "closingIssuesReferences", required=False)
        for entry in _require_conn_nodes(pr, "commits", required=False):
            if "commit" in entry:
                commit = entry.get("commit")
                if commit is None:
                    raise GitHubError("incomplete GraphQL payload: commit is null")
                if not isinstance(commit, Mapping):
                    raise GitHubError("incomplete GraphQL payload: commit is invalid")


def _check_page_info(value: Any) -> None:
    if isinstance(value, Mapping):
        page_info = value.get("pageInfo")
        if isinstance(page_info, Mapping) and page_info.get("hasNextPage") is True:
            raise GitHubError("incomplete GraphQL page")
        for item in value.values():
            _check_page_info(item)
    elif isinstance(value, list):
        for item in value:
            _check_page_info(item)


def _find_status_comment(
    comments: Sequence[Mapping[str, Any]],
    marker: str,
    *,
    trusted_author: str | None = None,
) -> dict[str, Any] | None:
    matches: list[dict[str, Any]] = []
    for comment in comments:
        body = str(comment.get("body") or "")
        first_line = ""
        for line in body.splitlines():
            if line.strip():
                first_line = line
                break
        if not first_line or first_line.strip().lower() != marker.lower():
            continue
        matches.append(dict(comment))
    if not matches:
        return None
    if len(matches) > 1:
        raise GitHubError("multiple status comments match marker; refusing to overwrite")
    match = matches[0]
    if trusted_author is not None:
        user = match.get("user")
        login = user.get("login") if isinstance(user, Mapping) else None
        if (
            not isinstance(login, str)
            or not login.strip()
            or login.strip().lower() != trusted_author.strip().lower()
        ):
            raise GitHubError(
                "status comment is not owned by trusted viewer; refusing to overwrite or duplicate"
            )
    return match


def sync_epic(
    owner: str,
    repo: str,
    epic_num: int,
    *,
    client: GitHubClient | None = None,
    hd_cache: Path | None = None,
    lock_dir: Path | None = None,
    discover_workers: Callable[[frozenset[int]], list[LiveWorker]] | None = None,
    dry_run: bool = False,
) -> SyncResult:
    gh = client if client is not None else GitHubClient()
    target_repo = f"{owner}/{repo}".lower()

    def build_result(data: Mapping[str, Any]) -> SyncResult:
        _validate_epic_data(data, owner, repo, epic_num)
        _check_page_info(data)
        issue = data["issue"]
        issue_numbers = _collect_issue_numbers(issue, epic_num, target_repo)
        if discover_workers is not None:
            workers = list(discover_workers(issue_numbers))
        else:
            workers = discover_live_workers(owner, repo, epic_num, issue_numbers, hd_cache=hd_cache)
        body = render_epic_markdown(owner, repo, epic_num, data, workers)
        return SyncResult("dry-run", 0, body, issue_numbers, tuple(workers))

    if dry_run:
        return build_result(gh.fetch_epic(owner, repo, epic_num))

    cache = hd_cache if hd_cache is not None else default_hd_cache()
    locks = lock_dir if lock_dir is not None else cache / "epic-status-locks"
    slug = f"{owner.lower()}-{repo.lower()}-epic-{epic_num}"
    lock_path = locks / f"{slug}.sync.lock"
    fd = _acquire_blocking_lock(lock_path)
    try:
        data = gh.fetch_epic(owner, repo, epic_num)
        _validate_epic_data(data, owner, repo, epic_num)
        _check_page_info(data)
        issue = data["issue"]
        issue_numbers = _collect_issue_numbers(issue, epic_num, target_repo)
        if discover_workers is not None:
            workers = list(discover_workers(issue_numbers))
        else:
            workers = discover_live_workers(owner, repo, epic_num, issue_numbers, hd_cache=hd_cache)
        body = render_epic_markdown(owner, repo, epic_num, data, workers)
        marker = f"<!-- llstack-status:v1 repo={target_repo} epic={epic_num} -->"
        viewer = data.get("viewer")
        trusted_author: str | None = None
        if isinstance(viewer, Mapping):
            login = viewer.get("login")
            if isinstance(login, str) and login.strip():
                trusted_author = login.strip()
        comments = gh.list_comments(owner, repo, epic_num)
        existing = _find_status_comment(comments, marker, trusted_author=trusted_author)
        if existing is None:
            created = gh.create_comment(owner, repo, epic_num, body)
            comment_url = str(created.get("html_url") or "")
            node_id = created.get("node_id")
            pinned = False
            if isinstance(node_id, str) and node_id:
                try:
                    pinned = gh.pin_comment(node_id)
                except GitHubError as error:
                    print(
                        "epic_status: warning: created status comment "
                        f"({comment_url}) but could not pin it: {error}",
                        file=sys.stderr,
                    )
                    pinned = False
            return SyncResult(
                "created",
                _comment_id(created),
                body,
                issue_numbers,
                tuple(workers),
                pinned=pinned,
                comment_url=comment_url,
            )
        comment_id = _comment_id(existing)
        existing_body = str(existing.get("body") or "")
        comment_url = str(existing.get("html_url") or "")
        pinned = _ensure_existing_comment_pinned(gh, existing, comment_url)
        if normalize_for_diff(existing_body) == normalize_for_diff(body):
            return SyncResult(
                "noop",
                comment_id,
                body,
                issue_numbers,
                tuple(workers),
                pinned=pinned,
                comment_url=comment_url,
            )
        gh.update_comment(owner, repo, comment_id, body)
        return SyncResult(
            "updated",
            comment_id,
            body,
            issue_numbers,
            tuple(workers),
            pinned=pinned,
            comment_url=comment_url,
        )
    finally:
        _release_lock(fd)


def _ensure_existing_comment_pinned(
    gh: GitHubClient, existing: Mapping[str, Any], comment_url: str
) -> bool:
    existing_pinned = existing.get("isPinned")
    if isinstance(existing_pinned, bool) and existing_pinned:
        return True
    node_id = existing.get("node_id")
    if not isinstance(node_id, str) or not node_id:
        return existing_pinned is True
    if not isinstance(existing_pinned, bool):
        try:
            known = gh.is_comment_pinned(node_id)
        except GitHubError:
            known = None
        if known is True:
            return True
        if known is None:
            return False
    try:
        pinned = gh.pin_comment(node_id)
    except GitHubError as error:
        print(
            "epic_status: warning: status comment "
            f"({comment_url}) is not pinned but could not pin it: {error}",
            file=sys.stderr,
        )
        return False
    return pinned


def _acquire_lock(lock_path: Path) -> int | None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as error:
        os.close(fd)
        if error.errno in (errno.EACCES, errno.EAGAIN):
            return None
        raise
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode("ascii"))
    return fd


def _acquire_blocking_lock(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
    except OSError:
        os.close(fd)
        raise
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode("ascii"))
    return fd


def _release_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def watch_epic(
    owner: str,
    repo: str,
    epic_num: int,
    *,
    client: GitHubClient | None = None,
    interval: int = 180,
    once: bool = False,
    best_effort: bool = False,
    hd_cache: Path | None = None,
    lock_dir: Path | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    workers_fn: Callable[[], Sequence[LiveWorker]] | None = None,
) -> int:
    cache = hd_cache if hd_cache is not None else default_hd_cache()
    locks = lock_dir if lock_dir is not None else cache / "epic-status-locks"
    slug = f"{owner.lower()}-{repo.lower()}-epic-{epic_num}"
    lock_path = locks / f"{slug}.lock"
    fd = _acquire_lock(lock_path)
    if fd is None:
        print(
            f"epic_status: watcher already running for {owner}/{repo} epic #{epic_num}",
            file=sys.stderr,
        )
        return 0
    try:
        gh = client if client is not None else GitHubClient()
        session_name = current_session_dir_name() if workers_fn is None else None

        def discover(issue_numbers: frozenset[int]) -> list[LiveWorker]:
            if workers_fn is not None:
                return list(workers_fn())
            return discover_live_workers(owner, repo, epic_num, issue_numbers, hd_cache=cache)

        def discover_for_watch(
            result: SyncResult | None, issue_numbers: frozenset[int]
        ) -> list[LiveWorker]:
            if workers_fn is not None:
                return list(result.workers) if result is not None else list(workers_fn())
            return discover_live_workers(
                owner,
                repo,
                epic_num,
                issue_numbers,
                hd_cache=cache,
                session_filter=session_name,
            )

        def run_sync() -> SyncResult:
            return sync_epic(
                owner,
                repo,
                epic_num,
                client=gh,
                hd_cache=cache,
                discover_workers=discover,
            )

        def run_sync_checked() -> tuple[SyncResult | None, int | None]:
            try:
                return run_sync(), None
            except (
                GitHubError,
                OSError,
                subprocess.SubprocessError,
                json.JSONDecodeError,
            ) as error:
                if not best_effort:
                    print(f"epic_status: {error}", file=sys.stderr)
                    return None, 1
                print(f"epic_status: warning: {error}", file=sys.stderr)
                return None, None

        def published_session_workers(result: SyncResult | None) -> list[LiveWorker]:
            if result is None or workers_fn is not None or session_name is None:
                return []
            return [worker for worker in result.workers if worker.session == session_name]

        last_issue_numbers: frozenset[int] = frozenset({epic_num})
        result, error_code = run_sync_checked()
        if error_code is not None:
            return error_code
        if result is not None:
            last_issue_numbers = result.issue_numbers
        if once:
            return 0
        if workers_fn is None and session_name is None:
            print(
                "epic_status: no active session env; exiting after single sync",
                file=sys.stderr,
            )
            return 0
        workers = discover_for_watch(result, last_issue_numbers)
        if (
            workers_fn is None
            and session_name is not None
            and published_session_workers(result)
            and not workers
        ):
            final_result, error_code = run_sync_checked()
            if error_code is not None:
                return error_code
            if final_result is not None:
                last_issue_numbers = final_result.issue_numbers
            workers = discover_for_watch(final_result, last_issue_numbers)
        while workers:
            sleep_fn(float(interval))
            result, error_code = run_sync_checked()
            if error_code is not None:
                return error_code
            if result is not None:
                last_issue_numbers = result.issue_numbers
            if workers_fn is None and session_name is not None:
                workers = discover_for_watch(result, last_issue_numbers)
                if published_session_workers(result) and not workers:
                    final_result, error_code = run_sync_checked()
                    if error_code is not None:
                        return error_code
                    if final_result is not None:
                        last_issue_numbers = final_result.issue_numbers
                    workers = discover_for_watch(final_result, last_issue_numbers)
            else:
                workers = discover_for_watch(result, last_issue_numbers)
        return 0
    finally:
        _release_lock(fd)


def parse_epic_arg(value: str) -> int:
    text = value.strip()
    if text.startswith("#"):
        text = text[1:]
    if not text.isdigit():
        raise argparse.ArgumentTypeError("epic must be a positive integer")
    number = int(text)
    if number <= 0:
        raise argparse.ArgumentTypeError("epic must be a positive integer")
    return number


def parse_interval_arg(value: str) -> int:
    text = value.strip()
    if not text.isdigit():
        raise argparse.ArgumentTypeError("interval must be an integer >= 10")
    number = int(text)
    if number < 10:
        raise argparse.ArgumentTypeError("interval must be an integer >= 10")
    return number


def _parse_repo_slug(slug: str) -> tuple[str, str]:
    owner, sep, repo = slug.strip().partition("/")
    if not sep or not owner or not repo or "/" in repo:
        raise ValueError(f"invalid repo {slug!r}: expected OWNER/REPO")
    return owner, repo


def main(
    argv: Sequence[str] | None = None,
    *,
    client: GitHubClient | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    hd_cache: Path | None = None,
    lock_dir: Path | None = None,
    workers_fn: Callable[[], Sequence[LiveWorker]] | None = None,
) -> int:
    parser = argparse.ArgumentParser(prog="epic_status.py")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser("sync")
    sync_parser.add_argument("--epic", required=True, type=parse_epic_arg)
    sync_parser.add_argument("--repo")
    sync_parser.add_argument("--dry-run", action="store_true")
    sync_parser.add_argument("--best-effort", action="store_true")
    sync_parser.add_argument("--hd-cache", type=Path)

    watch_parser = subparsers.add_parser("watch")
    watch_parser.add_argument("--epic", required=True, type=parse_epic_arg)
    watch_parser.add_argument("--repo")
    watch_parser.add_argument("--interval", type=parse_interval_arg, default=180)
    watch_parser.add_argument("--best-effort", action="store_true")
    watch_parser.add_argument("--hd-cache", type=Path)
    watch_parser.add_argument("--lock-dir", type=Path)
    watch_parser.add_argument("--once", action="store_true")

    args = parser.parse_args(argv)
    gh = client if client is not None else GitHubClient()
    if args.repo:
        try:
            owner, repo = _parse_repo_slug(str(args.repo))
        except ValueError as error:
            parser.error(str(error))
    else:
        try:
            owner, repo = _parse_repo_slug(gh.resolve_repo())
        except (GitHubError, OSError, ValueError) as error:
            if args.best_effort:
                print(f"epic_status: warning: {error}", file=sys.stderr)
                return 0
            print(f"epic_status: {error}", file=sys.stderr)
            return 1

    cache = args.hd_cache if args.hd_cache is not None else hd_cache
    if args.command == "sync":
        try:
            result = sync_epic(
                owner,
                repo,
                int(args.epic),
                client=gh,
                hd_cache=cache,
                dry_run=bool(args.dry_run),
            )
        except (
            GitHubError,
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
        ) as error:
            if args.best_effort:
                print(f"epic_status: warning: {error}", file=sys.stderr)
                return 0
            print(f"epic_status: {error}", file=sys.stderr)
            return 1
        if args.dry_run:
            print(result.body)
        return 0
    if args.command == "watch":
        locks = args.lock_dir if args.lock_dir is not None else lock_dir
        return watch_epic(
            owner,
            repo,
            int(args.epic),
            client=gh,
            interval=int(args.interval),
            once=bool(args.once),
            best_effort=bool(args.best_effort),
            hd_cache=cache,
            lock_dir=locks,
            sleep_fn=sleep_fn,
            workers_fn=workers_fn,
        )
    parser.error("unknown command")
    return 2


def _run() -> None:
    raise SystemExit(main())


if __name__ == "__main__" and Path(sys.argv[0]).resolve() == Path(__file__).resolve():
    _run()
