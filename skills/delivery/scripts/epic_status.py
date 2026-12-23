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

GRAPHQL_QUERY = """
query($owner: String!, $repo: String!, $num: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $num) {
      number title state url
      labels(first: 10) { nodes { name } }
      subIssues(first: 100) {
        nodes {
          number title state
          labels(first: 10) { nodes { name } }
          subIssuesSummary { total completed percentCompleted }
          blockedBy(first: 20) { nodes { number state } }
          subIssues(first: 30) {
            nodes { number title state }
          }
        }
      }
    }
    pullRequests(first: 50, states: OPEN, orderBy: {field: UPDATED_AT, direction: DESC}) {
      nodes {
        number title state isDraft headRefName baseRefName
        closingIssuesReferences(first: 10) { nodes { number } }
        commits(last: 1) {
          nodes {
            commit {
              statusCheckRollup { state }
            }
          }
        }
      }
    }
  }
}
"""

TIMESTAMP_RE = re.compile(r"[ \t]*·[ \t]*\*обновлено [^*\n]+\*")
ISSUE_NUMBER_RE = re.compile(r"(?:^|[-_/ #])(\d{1,6})(?:$|[-_/])")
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


@dataclass(frozen=True)
class SyncResult:
    action: str
    comment_id: int
    body: str
    issue_numbers: frozenset[int] = frozenset()
    workers: tuple[LiveWorker, ...] = ()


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


class GitHubClient:
    def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
        raw = _run_gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={GRAPHQL_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"repo={repo}",
                "-F",
                f"num={num}",
            ]
        )
        payload = _parse_json_object(raw, "GraphQL response")
        errors = payload.get("errors")
        if errors:
            raise GitHubError(f"GraphQL error: {errors}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise GitHubError("missing GraphQL data")
        repository = data.get("repository")
        if not isinstance(repository, dict):
            raise GitHubError("missing repository in GraphQL data")
        return cast(dict[str, Any], repository)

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


def is_pid_alive(pid: int, expected_starttime: str | None) -> bool:
    if pid <= 0:
        return False
    proc_stat = Path(f"/proc/{pid}/stat")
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
    if Path("/proc").is_dir():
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


def discover_live_workers(
    owner: str,
    repo: str,
    epic_num: int,
    epic_issue_set: Collection[int] | None = None,
    *,
    hd_cache: Path | None = None,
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

    workers: list[LiveWorker] = []
    for meta_path in sorted(sessions_root.glob("*/*.meta.json")):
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
        if state not in ("working", "starting", "blocked_ui"):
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
        cwd = cwd_sidecar or str(meta.get("cwd") or "")
        role = _read_sidecar(session_dir, name, "role") or str(meta.get("role") or "")
        epic_sidecar = _read_sidecar(session_dir, name, "epic")
        issue_sidecar = _read_sidecar(session_dir, name, "issue")
        explicit_epic_raw = (
            epic_sidecar if epic_sidecar is not None else _as_optional_str(meta.get("epic"))
        )
        explicit_issue_raw = (
            issue_sidecar if issue_sidecar is not None else _as_optional_str(meta.get("issue"))
        )
        explicit_epic = (
            explicit_epic_raw.strip().lstrip("#") if explicit_epic_raw is not None else None
        )
        explicit_issue = (
            explicit_issue_raw.strip().lstrip("#") if explicit_issue_raw is not None else None
        )

        if explicit_epic is not None and explicit_epic != epic_key:
            continue

        resolved_repo = repo_lookup(cwd) if cwd else None
        worker_repo = resolved_repo.lower() if resolved_repo else None
        if worker_repo is not None and worker_repo != target_repo:
            continue
        if worker_repo is None and explicit_epic != epic_key:
            continue

        linked_issue = ""
        linked = False
        if explicit_epic == epic_key:
            linked = True
            if explicit_issue and explicit_issue.isdigit():
                linked_issue = explicit_issue
        elif explicit_issue and explicit_issue.isdigit() and int(explicit_issue) in issue_set:
            linked = True
            linked_issue = explicit_issue
        else:
            branch = branch_lookup(cwd) if cwd else None
            basename = Path(cwd).name if cwd else ""
            candidates = " ".join(part for part in (branch or "", basename) if part)
            for match in ISSUE_NUMBER_RE.finditer(candidates):
                number = int(match.group(1))
                if number in issue_set:
                    linked = True
                    linked_issue = str(number)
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
            )
        )
    return workers


def _collect_issue_numbers(issue: Mapping[str, Any], epic_num: int) -> frozenset[int]:
    numbers = {epic_num}
    for raw in issue.get("subIssues", {}).get("nodes", []):
        number = int(raw["number"])
        numbers.add(number)
        for leaf in raw.get("subIssues", {}).get("nodes", []):
            numbers.add(int(leaf["number"]))
    return frozenset(numbers)


def render_epic_markdown(
    owner: str,
    repo: str,
    epic_num: int,
    data: Mapping[str, Any],
    workers: Sequence[LiveWorker] = (),
) -> str:
    issue = data["issue"]
    open_prs = data["pullRequests"]["nodes"]

    nodes: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for raw in issue["subIssues"]["nodes"]:
        node: dict[str, Any] = {
            "num": int(raw["number"]),
            "title": str(raw["title"]),
            "code": short_code(str(raw["title"]), int(raw["number"])),
            "state": str(raw["state"]),
            "labels": [str(label["name"]) for label in raw["labels"]["nodes"]],
            "sub_done": int(raw["subIssuesSummary"]["completed"]),
            "sub_total": int(raw["subIssuesSummary"]["total"]),
            "leaves": list(raw["subIssues"]["nodes"]),
            "blocked_by": list(raw["blockedBy"]["nodes"]),
            "blocks": [],
        }
        nodes[node["num"]] = node
        order.append(node["num"])

    for nnum, node in nodes.items():
        for blocker in node["blocked_by"]:
            bnum = int(blocker["number"])
            if bnum in nodes:
                nodes[bnum]["blocks"].append(nnum)

    leaf_to_parent: dict[int, int] = {}
    for nnum, node in nodes.items():
        leaf_to_parent[nnum] = nnum
        for leaf_node in node["leaves"]:
            leaf_to_parent[int(leaf_node["number"])] = nnum

    prs_by_node: dict[int, list[dict[str, Any]]] = {}
    for pr in open_prs:
        targets = {int(ref["number"]) for ref in pr["closingIssuesReferences"]["nodes"]}
        searchable = f"{pr.get('headRefName', '')} {pr.get('title', '')}"
        for match in re.findall(r"(?:#|/)(\d{1,6})\b", searchable):
            targets.add(int(match))
        for target in targets:
            if target in leaf_to_parent:
                prs_by_node.setdefault(leaf_to_parent[target], []).append(pr)

    workers_by_node: dict[int, list[LiveWorker]] = {}
    for worker in workers:
        issue_num = _parse_optional_int(worker.issue)
        if issue_num is not None and issue_num in leaf_to_parent:
            workers_by_node.setdefault(leaf_to_parent[issue_num], []).append(worker)

    wave_memo: dict[int, int] = {}

    def get_wave(nnum: int, seen: set[int]) -> int:
        if nnum in wave_memo:
            return wave_memo[nnum]
        if nnum in seen:
            return 0
        seen.add(nnum)
        best = 0
        for blocker in nodes[nnum]["blocked_by"]:
            bnum = int(blocker["number"])
            if bnum in nodes:
                best = max(best, get_wave(bnum, seen) + 1)
        wave_memo[nnum] = best
        return best

    for nnum in order:
        nodes[nnum]["wave"] = get_wave(nnum, set())

    top_total = len(nodes)
    top_done = sum(1 for node in nodes.values() if node["state"] == "CLOSED")
    has_nested = any(node["sub_total"] > 0 for node in nodes.values())
    task_total = sum(int(node["sub_total"]) or 1 for node in nodes.values())
    task_done = sum(
        int(node["sub_done"]) if node["sub_total"] else (1 if node["state"] == "CLOSED" else 0)
        for node in nodes.values()
    )
    task_pct = round(100 * task_done / task_total) if task_total else 0
    open_set = {nnum for nnum, node in nodes.items() if node["state"] == "OPEN"}
    common_pref = detect_common_prefix([str(node["title"]) for node in nodes.values()])

    status_of: dict[int, str] = {}
    anomalies: list[dict[str, Any]] = []
    active_rows: list[tuple[int, dict[str, Any], str, str, str]] = []
    for nnum in order:
        node = nodes[nnum]
        if node["state"] == "CLOSED":
            status_of[nnum] = "done"
            continue
        open_internal = [
            int(blocker["number"])
            for blocker in node["blocked_by"]
            if int(blocker["number"]) in open_set
        ]
        open_external = [
            int(blocker["number"])
            for blocker in node["blocked_by"]
            if int(blocker["number"]) not in nodes and blocker["state"] == "OPEN"
        ]
        open_leaves = [leaf_node for leaf_node in node["leaves"] if leaf_node["state"] == "OPEN"]
        linked_prs = prs_by_node.get(nnum, [])
        linked_workers = workers_by_node.get(nnum, [])

        if node["sub_total"] > 0 and node["sub_done"] == node["sub_total"]:
            status_of[nnum] = "ready_close"
            anomalies.append(node)
            active_rows.append(
                (
                    99,
                    node,
                    "пора закрыть",
                    f"`{node['sub_done']}/{node['sub_total']}` · **100%**",
                    "все подзадачи закрыты, блок OPEN",
                )
            )
            continue
        if open_internal or open_external:
            status_of[nnum] = "blocked"
            continue

        if linked_prs:
            pr = linked_prs[0]
            ci = None
            commit_nodes = pr.get("commits", {}).get("nodes", [])
            if commit_nodes:
                rollup = commit_nodes[0].get("commit", {}).get("statusCheckRollup")
                if rollup:
                    ci = rollup.get("state")
            if ci == "SUCCESS" and not pr.get("isDraft", False):
                pct, stage = 90, "PR зелёный"
            else:
                pct, stage = 75, "PR открыт"
            status_of[nnum] = "in_progress"
            prog = f"**~{pct}%**"
            note = f"PR #{pr['number']} ({ci or 'checks'})"
        elif linked_workers:
            worker = linked_workers[0]
            pct = 50
            status_of[nnum] = "in_progress"
            stage = "агент работает"
            tool = worker.last_tool or worker.tool or worker.state
            prog = f"**~{pct}%**"
            note = f"{worker.name} ({tool})"
        elif node["sub_total"] > 0 and node["sub_done"] > 0:
            pct = round(100 * node["sub_done"] / node["sub_total"])
            status_of[nnum] = "in_progress"
            stage = "в работе"
            remaining = ", ".join(f"#{item['number']}" for item in open_leaves[:3])
            if len(open_leaves) > 3:
                remaining += f" +{len(open_leaves) - 3}"
            prog = f"`{node['sub_done']}/{node['sub_total']}` · **{pct}%**"
            note = f"осталось: {remaining}"
        elif "needs-info" in node["labels"] or "ready-for-human" in node["labels"]:
            pct = 0
            status_of[nnum] = "human"
            stage = "ждёт человека"
            labels = ", ".join(
                f"`{label}`"
                for label in node["labels"]
                if label in ("needs-info", "ready-for-human", "rework")
            )
            prog = "**0%**"
            note = labels or "—"
        else:
            pct = 0
            status_of[nnum] = "ready"
            stage = "можно брать"
            unblocks = [blocked for blocked in node["blocks"] if blocked in open_set]
            if unblocks:
                names = ", ".join(f"#{blocked}" for blocked in unblocks[:3])
                if len(unblocks) > 3:
                    names += f" +{len(unblocks) - 3}"
                note = f"разблокирует {names}"
            else:
                note = "—"
            prog = f"`0/{node['sub_total']}` · **0%**" if node["sub_total"] else "**0%**"
        active_rows.append((pct, node, stage, prog, note))

    active_rows.sort(key=lambda row: (-row[0], int(row[1]["wave"]), int(row[1]["num"])))
    parent_all_done = top_total > 0 and top_done == top_total and str(issue["state"]) == "OPEN"

    now_str = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %z")

    lines = [
        f"<!-- llstack-status:v1 repo={owner}/{repo} epic={epic_num} -->",
        f"### Статус эпика #{epic_num} — {issue['title']}",
        "",
    ]
    if has_nested:
        lines.append(
            f"`{bar(task_done, task_total)}` **{task_done} из {task_total} конечных подзадач "
            f"({task_pct}%)** · закрыто **{top_done}/{top_total}** блоков · "
            f"*обновлено {now_str}*"
        )
    else:
        lines.append(
            f"`{bar(top_done, top_total)}` **{top_done} из {top_total} задач ({task_pct}%)** · "
            f"*обновлено {now_str}*"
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
                f"#{blocked}" for blocked in anomaly["blocks"] if blocked in open_set
            )
            extra = f" (держит {blocks})" if blocks else ""
            lines.append(
                f"> **#{anomaly['num']}** — все `{anomaly['sub_done']}/{anomaly['sub_total']}` "
                f"подзадач закрыты, но блок ещё `OPEN`{extra}."
            )
        lines.append("")

    internal_edges: list[tuple[int, int]] = []
    for nnum in order:
        for blocker in nodes[nnum]["blocked_by"]:
            bnum = int(blocker["number"])
            if bnum in nodes:
                internal_edges.append((bnum, nnum))
    ext_by_target: dict[int, list[int]] = {}
    for nnum in order:
        node = nodes[nnum]
        if node["state"] != "OPEN":
            continue
        exts = [
            int(blocker["number"])
            for blocker in node["blocked_by"]
            if int(blocker["number"]) not in nodes and blocker["state"] == "OPEN"
        ]
        if exts:
            ext_by_target[nnum] = exts
    edge_count = len(internal_edges) + len(ext_by_target)

    if edge_count > 0:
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

        for nnum in order:
            node = nodes[nnum]
            if node["state"] == "CLOSED" and compact_done:
                label = f"✓ {escape_mermaid_label(str(node['code']))}"
            elif node["state"] == "CLOSED":
                short = escape_mermaid_label(clean_short(str(node["title"]), 24, common_pref))
                label = f"✓ #{nnum}<br/>{short}"
            else:
                progress = f" · {node['sub_done']}/{node['sub_total']}" if node["sub_total"] else ""
                short = escape_mermaid_label(clean_short(str(node["title"]), 24, common_pref))
                label = f"#{nnum}{progress}<br/>{short}"
            lines.append(f'  N{nnum}["{label}"]')

        for tnum, exts in ext_by_target.items():
            blocker_word = ru_plural(
                len(exts), "внешн. блокер", "внешн. блокера", "внешн. блокеров"
            )
            lines.append(f'  EXT{tnum}["{len(exts)} {blocker_word}"]')

        lines.append("")
        for bnum, nnum in internal_edges:
            lines.append(f"  N{bnum} --> N{nnum}")
        for tnum in ext_by_target:
            lines.append(f"  EXT{tnum} -.-> N{tnum}")

        lines.append("")
        for status_key, class_name in (
            ("done", "done"),
            ("ready_close", "readyClose"),
            ("in_progress", "inProgress"),
            ("ready", "ready"),
            ("human", "human"),
            ("blocked", "blocked"),
        ):
            ids = [f"N{nnum}" for nnum in order if status_of[nnum] == status_key]
            if ids:
                lines.append(f"  class {','.join(ids)} {class_name}")
        if ext_by_target:
            lines.append(f"  class {','.join(f'EXT{target}' for target in ext_by_target)} ext")
        lines.append("```")
        lines.append(
            "<sub>🟢 закрыта · 💚 100% подзадач готово · 🟠 в работе · 🔵 можно брать · "
            "🟣 ждёт человека · ⬜ ждёт блокеров</sub>"
        )
        lines.append("")

    if active_rows:
        lines.append("#### Активный фронт (свободно или в работе)")
        lines.append("| Задача | Стадия | Готово | Детали |")
        lines.append("|---|---|---|---|")
        for _, node, stage, prog, note in active_rows[:12]:
            short = clean_short(str(node["title"]), 42, common_pref)
            lines.append(f"| #{node['num']} — {short} | `{stage}` | {prog} | {note} |")
        if len(active_rows) > 12:
            lines.append(f"| _…и ещё {len(active_rows) - 12} свободных задач_ | | | |")
        lines.append("")

    if workers:
        lines.append("#### Сейчас работают (hd)")
        lines.append("| Агент | Задача | Статус | Действие |")
        lines.append("|---|---|---|---|")
        for worker in workers:
            task = f"#{worker.issue.lstrip('#')}" if worker.issue.strip() else "—"
            agent = f"{worker.name} ({worker.role})" if worker.role else worker.name
            action = worker.last_tool or worker.tool or "—"
            lines.append(f"| {agent} | {task} | `{worker.state}` | `{action}` |")
        lines.append("")

    waves: dict[int, list[dict[str, Any]]] = {}
    for nnum in order:
        waves.setdefault(int(nodes[nnum]["wave"]), []).append(nodes[nnum])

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
            wave_done = sum(1 for item in wave_nodes if item["state"] == "CLOSED")
            wave_total = len(wave_nodes)
            wave_pct = round(100 * wave_done / wave_total) if wave_total else 0
            mark = "✅" if wave_done == wave_total else "🔄"
            nums = ", ".join(f"#{item['num']}" for item in wave_nodes[:6])
            if len(wave_nodes) > 6:
                nums += f" +{len(wave_nodes) - 6}"
            lines.append(
                f"| {mark} **Волна {wave}** | `{wave_done}/{wave_total}` ({nums}) | "
                f"`{bar(wave_done, wave_total, 8)}` {wave_pct}% |"
            )
        lines.append("")
        lines.append("</details>")
        lines.append("")

    if edge_count == 0:
        lines.append("_Зависимостей blockedBy между задачами этого эпика нет._")

    return "\n".join(lines)


def _comment_id(comment: Mapping[str, Any]) -> int:
    value = comment.get("id", 0)
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _find_status_comment(
    comments: Sequence[Mapping[str, Any]], marker: str
) -> dict[str, Any] | None:
    for comment in comments:
        if marker in str(comment.get("body") or ""):
            return dict(comment)
    return None


def sync_epic(
    owner: str,
    repo: str,
    epic_num: int,
    *,
    client: GitHubClient | None = None,
    hd_cache: Path | None = None,
    discover_workers: Callable[[frozenset[int]], list[LiveWorker]] | None = None,
    dry_run: bool = False,
) -> SyncResult:
    gh = client if client is not None else GitHubClient()
    data = gh.fetch_epic(owner, repo, epic_num)
    issue = data["issue"]
    issue_numbers = _collect_issue_numbers(issue, epic_num)
    if discover_workers is not None:
        workers = list(discover_workers(issue_numbers))
    else:
        workers = discover_live_workers(owner, repo, epic_num, issue_numbers, hd_cache=hd_cache)
    body = render_epic_markdown(owner, repo, epic_num, data, workers)
    if dry_run:
        return SyncResult("dry-run", 0, body, issue_numbers, tuple(workers))
    marker = f"<!-- llstack-status:v1 repo={owner}/{repo} epic={epic_num} -->"
    comments = gh.list_comments(owner, repo, epic_num)
    existing = _find_status_comment(comments, marker)
    if existing is None:
        created = gh.create_comment(owner, repo, epic_num, body)
        return SyncResult("created", _comment_id(created), body, issue_numbers, tuple(workers))
    comment_id = _comment_id(existing)
    existing_body = str(existing.get("body") or "")
    if normalize_for_diff(existing_body) == normalize_for_diff(body):
        return SyncResult("noop", comment_id, body, issue_numbers, tuple(workers))
    gh.update_comment(owner, repo, comment_id, body)
    return SyncResult("updated", comment_id, body, issue_numbers, tuple(workers))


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
    slug = f"{owner}/{repo}".replace("/", "-")
    lock_path = locks / f"{slug}-epic-{epic_num}.lock"
    fd = _acquire_lock(lock_path)
    if fd is None:
        print(
            f"epic_status: watcher already running for {owner}/{repo} epic #{epic_num}",
            file=sys.stderr,
        )
        return 0
    try:
        gh = client if client is not None else GitHubClient()

        def discover(issue_numbers: frozenset[int]) -> list[LiveWorker]:
            if workers_fn is not None:
                return list(workers_fn())
            return discover_live_workers(owner, repo, epic_num, issue_numbers, hd_cache=cache)

        def run_sync() -> SyncResult:
            return sync_epic(
                owner,
                repo,
                epic_num,
                client=gh,
                hd_cache=cache,
                discover_workers=discover,
            )

        last_issue_numbers: frozenset[int] = frozenset({epic_num})
        try:
            result: SyncResult | None = run_sync()
        except (
            GitHubError,
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
        ) as error:
            if not best_effort:
                print(f"epic_status: {error}", file=sys.stderr)
                return 1
            print(f"epic_status: warning: {error}", file=sys.stderr)
            result = None
        if result is not None:
            last_issue_numbers = result.issue_numbers
        if once:
            return 0
        workers = list(result.workers) if result is not None else discover(last_issue_numbers)
        while workers:
            sleep_fn(float(interval))
            try:
                result = run_sync()
            except (
                GitHubError,
                OSError,
                subprocess.SubprocessError,
                json.JSONDecodeError,
            ) as error:
                if not best_effort:
                    print(f"epic_status: {error}", file=sys.stderr)
                    return 1
                print(f"epic_status: warning: {error}", file=sys.stderr)
                workers = discover(last_issue_numbers)
                continue
            last_issue_numbers = result.issue_numbers
            workers = list(result.workers)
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
