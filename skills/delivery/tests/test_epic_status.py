from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from epic_status import (  # noqa: E402
    GitHubClient,
    GitHubError,
    LiveWorker,
    _validate_epic_data,
    discover_live_workers,
    escape_mermaid_label,
    is_pid_alive,
    main,
    normalize_for_diff,
    parse_paginated_json_arrays,
    render_epic_markdown,
    sync_epic,
    watch_epic,
)


class FakeGitHubClient(GitHubClient):
    def __init__(self, data: dict[str, Any], comments: list[dict[str, Any]] | None = None) -> None:
        self.data = data
        self.comments: list[dict[str, Any]] = list(comments or [])
        self.create_calls: list[tuple[str, str, int, str]] = []
        self.update_calls: list[tuple[str, str, int, str]] = []
        self.fetch_calls = 0
        self.list_calls = 0
        self.issue_body_edits = 0
        self.pin_calls: list[str] = []
        self.is_pinned_calls: list[str] = []
        self.is_pinned_result: bool | None = True
        self._next_id = max((int(c["id"]) for c in self.comments), default=0) + 1

    def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
        self.fetch_calls += 1
        return self.data

    def list_comments(self, owner: str, repo: str, num: int) -> list[dict[str, Any]]:
        self.list_calls += 1
        pages = [self.comments[i : i + 30] for i in range(0, len(self.comments), 30)] or [[]]
        return parse_paginated_json_arrays("".join(json.dumps(page) for page in pages))

    def create_comment(self, owner: str, repo: str, num: int, body: str) -> dict[str, Any]:
        cid = self._next_id
        self._next_id += 1
        self.comments.append({"id": cid, "body": body})
        self.create_calls.append((owner, repo, num, body))
        return {"id": cid, "body": body}

    def update_comment(self, owner: str, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        for comment in self.comments:
            if int(comment["id"]) == comment_id:
                comment["body"] = body
        self.update_calls.append((owner, repo, comment_id, body))
        return {"id": comment_id, "body": body}

    def pin_comment(self, node_id: str) -> bool:
        self.pin_calls.append(node_id)
        return True

    def is_comment_pinned(self, node_id: str) -> bool | None:
        self.is_pinned_calls.append(node_id)
        return self.is_pinned_result


class ResolveFailingGitHubClient(GitHubClient):
    def resolve_repo(self) -> str:
        raise GitHubError("offline")


class FailAfterFirstFetchClient(FakeGitHubClient):
    def __init__(self, data: dict[str, Any]) -> None:
        super().__init__(data)
        self.successful_fetches = 0

    def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
        if self.successful_fetches >= 1:
            raise GitHubError("503")
        self.successful_fetches += 1
        return super().fetch_epic(owner, repo, num)


class FailingGitHubClient(GitHubClient):
    def __init__(self, message: str = "503") -> None:
        self.message = message
        self.fetch_calls = 0
        self.list_calls = 0
        self.create_calls = 0
        self.update_calls = 0

    def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
        self.fetch_calls += 1
        raise GitHubError(self.message)

    def list_comments(self, owner: str, repo: str, num: int) -> list[dict[str, Any]]:
        self.list_calls += 1
        raise AssertionError("list_comments must not be called after fetch_epic fails")

    def create_comment(self, owner: str, repo: str, num: int, body: str) -> dict[str, Any]:
        self.create_calls += 1
        raise AssertionError("create_comment must not be called after fetch_epic fails")

    def update_comment(self, owner: str, repo: str, comment_id: int, body: str) -> dict[str, Any]:
        self.update_calls += 1
        raise AssertionError("update_comment must not be called after fetch_epic fails")


def leaf(
    num: int, state: str = "CLOSED", title: str | None = None, *, repo: str | None = None
) -> dict[str, Any]:
    item: dict[str, Any] = {"number": num, "title": title or f"leaf {num}", "state": state}
    if repo is not None:
        item["repository"] = {"nameWithOwner": repo}
    return item


def top_node(
    num: int,
    title: str | None = None,
    *,
    state: str = "OPEN",
    labels: tuple[str, ...] = (),
    leaves: tuple[dict[str, Any], ...] = (),
    blocked_by: tuple[tuple[Any, ...], ...] = (),
    assignees: tuple[str, ...] = (),
) -> dict[str, Any]:
    done = sum(1 for item in leaves if item["state"] == "CLOSED")
    total = len(leaves)
    blockers: list[dict[str, Any]] = []
    for entry in blocked_by:
        if len(entry) == 3:
            n, s, blocker_repo = entry
            blockers.append(
                {
                    "number": n,
                    "state": s,
                    "repository": {"nameWithOwner": blocker_repo},
                }
            )
        else:
            n, s = entry
            blockers.append({"number": n, "state": s})
    return {
        "number": num,
        "title": title or f"Task {num}",
        "state": state,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "assignees": {"nodes": [{"login": login} for login in assignees]},
        "subIssuesSummary": {"total": total, "completed": done, "percentCompleted": 0},
        "blockedBy": {"nodes": blockers},
        "subIssues": {"nodes": [dict(item) for item in leaves]},
    }


def open_pr(
    num: int,
    *,
    closing: tuple[Any, ...] = (),
    draft: bool = False,
    ci: str | None = "SUCCESS",
    head: str = "feature",
    title: str | None = None,
) -> dict[str, Any]:
    rollup = {"state": ci} if ci is not None else None
    refs: list[dict[str, Any]] = []
    for entry in closing:
        if isinstance(entry, tuple):
            ref_num, ref_repo = entry
            refs.append({"number": ref_num, "repository": {"nameWithOwner": ref_repo}})
        else:
            refs.append({"number": entry})
    return {
        "number": num,
        "title": title if title is not None else f"PR {num}",
        "state": "OPEN",
        "isDraft": draft,
        "headRefName": head,
        "baseRefName": "main",
        "closingIssuesReferences": {"nodes": refs},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]},
    }


def epic_data(
    epic_num: int,
    title: str,
    *,
    state: str = "OPEN",
    children: list[dict[str, Any]],
    prs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "issue": {
            "number": epic_num,
            "title": title,
            "state": state,
            "url": f"https://github.com/o/r/issues/{epic_num}",
            "labels": {"nodes": []},
            "subIssues": {"nodes": children},
        },
        "pullRequests": {"nodes": list(prs or [])},
    }


def write_worker(
    hd_cache: Path,
    session: str,
    name: str,
    meta: dict[str, Any],
    *,
    sidecars: dict[str, str] | None = None,
) -> Path:
    session_dir = hd_cache / "sessions" / session
    session_dir.mkdir(parents=True, exist_ok=True)
    meta_path = session_dir / f"{name}.meta.json"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    for suffix, value in (sidecars or {}).items():
        (session_dir / f"{name}.{suffix}").write_text(value, encoding="utf-8")
    return meta_path


def worker_meta(pid: int, *, state: str = "working", cwd: str = "cwd-target") -> dict[str, Any]:
    return {
        "state": state,
        "pi_pid": pid,
        "pi_starttime": None,
        "holder_pid": None,
        "holder_starttime": None,
        "cwd": cwd,
        "tool": "bash",
        "last_tool": "pytest",
        "ctx": "",
    }


def live_worker(name: str = "w1", issue: str = "42") -> LiveWorker:
    return LiveWorker(
        name=name,
        state="working",
        cwd="/tmp/w",
        tool="bash",
        last_tool="pytest",
        role="worker",
        issue=issue,
        epic="40",
    )


def test_r1_sync_create_noop_update_and_pagination() -> None:
    data = epic_data(40, "Epic", children=[top_node(41), top_node(42)])
    initial = [{"id": i, "body": f"unrelated {i}"} for i in range(1, 35)]
    client = FakeGitHubClient(data, initial)

    created = sync_epic("o", "r", 40, client=client)
    assert created.action == "created"
    assert len(client.create_calls) == 1
    assert len(client.comments) == 35
    assert "<!-- llstack-status:v1 repo=o/r epic=40 -->" in client.comments[34]["body"]
    assert created.comment_id == 35

    noop = sync_epic("o", "r", 40, client=client)
    assert noop.action == "noop"
    assert len(client.create_calls) == 1
    assert len(client.update_calls) == 0

    client.data = epic_data(40, "Epic", children=[top_node(41, state="CLOSED"), top_node(42)])
    updated = sync_epic("o", "r", 40, client=client)
    assert updated.action == "updated"
    assert len(client.update_calls) == 1
    assert client.update_calls[0][2] == 35
    assert client.issue_body_edits == 0
    assert parse_paginated_json_arrays('[{"id":1}][{"id":2}]') == [{"id": 1}, {"id": 2}]


def test_normalize_for_diff_ignores_timestamp() -> None:
    first = "line · *обновлено 2026-01-01 10:00 +0000*\n"
    second = "line · *обновлено 2026-01-01 10:01 +0300*\n\n"
    assert normalize_for_diff(first) == normalize_for_diff(second)


def test_render_uses_local_timezone_timestamp() -> None:
    offset = datetime.now().astimezone().strftime("%z")
    markdown = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=[top_node(1)]))
    match = re.search(r"\*обновлено (\d{4}-\d{2}-\d{2} \d{2}:\d{2} ([+-]\d{4}))\*", markdown)
    assert match is not None
    assert match.group(2) == offset


def test_r2_nested_progress_and_warnings() -> None:
    block_10 = top_node(10, leaves=(leaf(100), leaf(101), leaf(102), leaf(103)))
    block_11 = top_node(
        11,
        leaves=(leaf(110), leaf(111, state="OPEN")),
        blocked_by=((10, "OPEN"),),
    )
    markdown = render_epic_markdown(
        "o", "r", 40, epic_data(40, "Epic", children=[block_10, block_11])
    )
    assert "5 из 6 конечных подзадач (83%)" in markdown
    assert "> [!WARNING]" in markdown
    assert "#10" in markdown
    assert "держит #11" in markdown

    closed_children = [top_node(n, state="CLOSED") for n in (1, 2, 3)]
    parent_md = render_epic_markdown(
        "o", "r", 124, epic_data(124, "Parent", children=closed_children)
    )
    assert "> [!WARNING]" in parent_md
    assert "#124" in parent_md
    assert "OPEN" in parent_md


def test_r3_zero_edges_no_mermaid_and_ignores_assignees() -> None:
    children = [top_node(n, assignees=("user",)) for n in (1, 2, 3)]
    markdown = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=children))
    assert "```mermaid" not in markdown
    assert "_Зависимостей blockedBy между задачами этого эпика нет._" in markdown
    assert "`в работе`" not in markdown
    assert "`взята в работу`" not in markdown
    assert markdown.count("`можно брать`") == 3


def test_r3_mermaid_compaction_prefix_and_escaping() -> None:
    children: list[dict[str, Any]] = []
    for n in range(1, 21):
        title = f"EF #630 · Task {n}"
        if n == 2:
            title = 'EF #630 · a "b" [c] (d) | <e>'
        blocked = ((n - 1, "CLOSED" if n == 2 else "OPEN"),) if n > 1 else ()
        children.append(
            top_node(n, title, state="CLOSED" if n == 1 else "OPEN", blocked_by=blocked)
        )
    markdown = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=children))
    assert "```mermaid" in markdown
    assert "flowchart LR" in markdown
    assert "✓ #1" in markdown

    start = markdown.index("```mermaid")
    end = markdown.index("```", start + 3)
    mermaid = markdown[start:end]
    assert "EF #630" not in mermaid
    labels = re.findall(r'N\d+\["(.*)"\]', mermaid)
    assert labels
    for label in labels:
        plain = label.replace("<br/>", "")
        assert '"' not in plain
        assert "[" not in plain
        assert "]" not in plain
        assert "|" not in plain
        assert "<e>" not in plain
        assert "<" not in plain
        assert ">" not in plain
    assert any("a 'b'" in label for label in labels)


def test_escape_mermaid_label_strips_syntax() -> None:
    escaped = escape_mermaid_label('a "b" [c] (d) {e} | <f>\n\tnext')
    for char in '"[](){}|<>':
        assert char not in escaped
    assert "next" in escaped


def test_r4_discover_live_workers_filters_and_links(tmp_path: Path) -> None:
    hd_cache = tmp_path / "hd"
    live_pid = 5000
    dead_pid = 6000
    for i in range(10):
        write_worker(
            hd_cache,
            f"s{i}",
            f"dead{i}",
            worker_meta(dead_pid + i),
            sidecars={"epic": "40", "issue": "42"},
        )
    write_worker(
        hd_cache,
        "s-other",
        "other",
        worker_meta(live_pid, cwd="cwd-other"),
        sidecars={"epic": "40", "issue": "42"},
    )
    write_worker(
        hd_cache,
        "s-999",
        "wrong-epic",
        worker_meta(live_pid),
        sidecars={"epic": "999", "issue": "42"},
    )
    write_worker(
        hd_cache,
        "s-40",
        "match",
        worker_meta(live_pid),
        sidecars={"epic": "40", "issue": "42"},
    )
    repos = {"cwd-target": "acme/widget", "cwd-other": "other/repo"}
    workers = discover_live_workers(
        "acme",
        "widget",
        40,
        {40, 42},
        hd_cache=hd_cache,
        is_pid_alive_fn=lambda pid, _start: pid == live_pid,
        resolve_repo_fn=lambda cwd: repos.get(cwd),
        resolve_branch_fn=lambda cwd: None,
    )
    assert len(workers) == 1
    assert workers[0].name == "match"
    assert workers[0].issue == "42"


def test_r4_branch_fallback_and_unknown_repo(tmp_path: Path) -> None:
    hd_cache = tmp_path / "hd"
    write_worker(
        hd_cache,
        "s-branch",
        "branch-worker",
        worker_meta(5000),
        sidecars={"cwd": "cwd-target"},
    )
    write_worker(
        hd_cache,
        "s-unknown",
        "unknown-worker",
        worker_meta(5000, cwd="cwd-unknown"),
        sidecars={"issue": "42"},
    )
    repos = {"cwd-target": "acme/widget"}
    workers = discover_live_workers(
        "acme",
        "widget",
        40,
        {40, 42},
        hd_cache=hd_cache,
        is_pid_alive_fn=lambda pid, _start: pid == 5000,
        resolve_repo_fn=lambda cwd: repos.get(cwd),
        resolve_branch_fn=lambda cwd: "feature/epic-42-work" if cwd == "cwd-target" else None,
    )
    assert [w.name for w in workers] == ["branch-worker"]
    assert workers[0].issue == "42"


def test_is_pid_alive_checks_starttime_and_zombie() -> None:
    if not Path("/proc").is_dir():
        pytest.skip("requires /proc")
    pid = os.getpid()
    assert is_pid_alive(pid, None)
    assert not is_pid_alive(pid, "not-the-starttime")
    assert not is_pid_alive(0, None)
    assert not is_pid_alive(9999999, None)

    child = subprocess.Popen([sys.executable, "-c", "pass"])
    try:
        stat_path = Path(f"/proc/{child.pid}/stat")
        became_zombie = False
        for _ in range(200):
            if stat_path.exists():
                content = stat_path.read_text(encoding="utf-8")
                rest = content[content.rfind(")") + 2 :].split()
                if rest and rest[0] == "Z":
                    became_zombie = True
                    break
            time.sleep(0.01)
        assert became_zombie
        assert not is_pid_alive(child.pid, None)
    finally:
        child.wait()


def test_r5_watch_lock_loop_and_final_sync(tmp_path: Path) -> None:
    data = epic_data(40, "Epic", children=[top_node(42)])
    client = FakeGitHubClient(data)
    hd_cache = tmp_path / "hd"
    lock_dir = tmp_path / "locks"
    live = [live_worker()]
    sequence = iter([live, live, []])
    sleeps: list[float] = []

    def sleep_fn(seconds: float) -> None:
        sleeps.append(seconds)

    code = watch_epic(
        "o",
        "r",
        40,
        client=client,
        interval=10,
        hd_cache=hd_cache,
        lock_dir=lock_dir,
        sleep_fn=sleep_fn,
        workers_fn=lambda: next(sequence),
    )
    assert code == 0
    assert len(client.create_calls) == 1
    assert len(client.update_calls) == 1
    assert len(sleeps) == 2

    lock_path = lock_dir / "o-r-epic-40.lock"
    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_r5_watch_no_workers_exits_without_sleep(tmp_path: Path) -> None:
    client = FakeGitHubClient(epic_data(40, "Epic", children=[top_node(42)]))
    sleeps: list[float] = []
    code = watch_epic(
        "o",
        "r",
        40,
        client=client,
        hd_cache=tmp_path / "hd",
        lock_dir=tmp_path / "locks",
        sleep_fn=sleeps.append,
        workers_fn=lambda: [],
    )
    assert code == 0
    assert sleeps == []
    assert len(client.create_calls) == 1


def test_r5_watch_best_effort_exits_when_workers_stop_during_api_outage(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = epic_data(40, "Epic", children=[top_node(42)])
    client = FailAfterFirstFetchClient(data)
    live = [live_worker()]
    sequence = iter([live, live, []])
    sleeps: list[float] = []
    lock_dir = tmp_path / "locks"
    code = watch_epic(
        "o",
        "r",
        40,
        client=client,
        interval=10,
        best_effort=True,
        hd_cache=tmp_path / "hd",
        lock_dir=lock_dir,
        sleep_fn=sleeps.append,
        workers_fn=lambda: next(sequence),
    )
    captured = capsys.readouterr()
    assert code == 0
    assert len(sleeps) == 2
    assert "epic_status: warning:" in captured.err
    assert len(client.create_calls) == 1
    lock_path = lock_dir / "o-r-epic-40.lock"
    fd = os.open(str(lock_path), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_r5_second_watcher_exits_when_lock_held(tmp_path: Path) -> None:
    lock_dir = tmp_path / "locks"
    lock_dir.mkdir()
    lock_path = lock_dir / "o-r-epic-40.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        client = FakeGitHubClient(epic_data(40, "Epic", children=[top_node(42)]))
        code = watch_epic(
            "o",
            "r",
            40,
            client=client,
            interval=10,
            hd_cache=tmp_path / "hd",
            lock_dir=lock_dir,
            sleep_fn=lambda _seconds: None,
        )
        assert code == 0
        assert client.fetch_calls == 0
        assert client.list_calls == 0
        assert client.create_calls == []
        assert client.update_calls == []
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_r6_best_effort_and_strict_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FailingGitHubClient("503")
    code = main(
        ["sync", "--epic", "40", "--repo", "o/r", "--best-effort"],
        client=client,
        hd_cache=tmp_path / "hd",
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "epic_status: warning:" in captured.err
    assert client.fetch_calls == 1
    assert client.list_calls == 0
    assert client.create_calls == 0
    assert client.update_calls == 0

    strict_client = FailingGitHubClient("503")
    code2 = main(
        ["sync", "--epic", "40", "--repo", "o/r"],
        client=strict_client,
        hd_cache=tmp_path / "hd",
    )
    captured2 = capsys.readouterr()
    assert code2 == 1
    assert "503" in captured2.err
    assert strict_client.create_calls == 0
    assert strict_client.update_calls == 0


def test_main_best_effort_on_repo_resolution_failure(
    capsys: pytest.CaptureFixture[str],
) -> None:
    client = ResolveFailingGitHubClient()
    code = main(["sync", "--epic", "40", "--best-effort"], client=client)
    captured = capsys.readouterr()
    assert code == 0
    assert "epic_status: warning:" in captured.err

    strict_client = ResolveFailingGitHubClient()
    code2 = main(["sync", "--epic", "40"], client=strict_client)
    captured2 = capsys.readouterr()
    assert code2 == 1
    assert "offline" in captured2.err


def test_cli_epic_interval_and_dry_run(tmp_path: Path) -> None:
    client = FakeGitHubClient(epic_data(40, "Epic", children=[top_node(42)]))
    code = main(
        ["sync", "--epic", "#40", "--repo", "o/r", "--dry-run"],
        client=client,
        hd_cache=tmp_path / "hd",
    )
    assert code == 0
    assert client.list_calls == 0
    assert client.create_calls == []
    assert client.update_calls == []

    with pytest.raises(SystemExit) as invalid_epic:
        main(["sync", "--epic", "0", "--repo", "o/r"], client=client)
    assert invalid_epic.value.code == 2

    with pytest.raises(SystemExit) as invalid_interval:
        main(
            ["watch", "--epic", "40", "--repo", "o/r", "--interval", "9"],
            client=client,
        )
    assert invalid_interval.value.code == 2


def test_review_fix_r1_marker_exact_line_trusted_author_and_ambiguity(tmp_path: Path) -> None:
    marker = "<!-- llstack-status:v1 repo=o/r epic=40 -->"
    data = epic_data(40, "Epic", children=[top_node(42)])
    quoted = {"id": 7, "body": f"Decision:\n{marker}"}
    actual = {"id": 8, "body": f"{marker}\nold"}
    client = FakeGitHubClient(data, [quoted, actual])
    result = sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / "hd")
    assert result.action == "updated"
    assert result.comment_id == 8
    assert client.comments[0]["body"] == quoted["body"]
    assert client.comments[1]["body"].startswith(marker)

    client_dup = FakeGitHubClient(data, [{"id": 7, "body": marker}, {"id": 8, "body": marker}])
    with pytest.raises(GitHubError, match="multiple status comments"):
        sync_epic("o", "r", 40, client=client_dup, hd_cache=tmp_path / "hd-dup")

    own = {"id": 9, "body": marker, "user": {"login": "me"}}
    other = {"id": 10, "body": marker, "user": {"login": "someone"}}
    data_viewer = dict(data)
    data_viewer["viewer"] = {"login": "me"}
    client_trust = FakeGitHubClient(data_viewer, [own])
    result_trust = sync_epic("o", "r", 40, client=client_trust, hd_cache=tmp_path / "hd-trust")
    assert result_trust.action == "updated"
    assert result_trust.comment_id == 9
    assert client_trust.comments[0]["body"].startswith(marker)

    client_foreign = FakeGitHubClient(data_viewer, [other])
    with pytest.raises(GitHubError, match="not owned by trusted viewer"):
        sync_epic("o", "r", 40, client=client_foreign, hd_cache=tmp_path / "hd-foreign")
    assert client_foreign.create_calls == []
    assert client_foreign.update_calls == []

    client_ambiguous = FakeGitHubClient(data_viewer, [other, own])
    with pytest.raises(GitHubError, match="multiple status comments"):
        sync_epic("o", "r", 40, client=client_ambiguous, hd_cache=tmp_path / "hd-ambig")
    assert client_ambiguous.create_calls == []
    assert client_ambiguous.update_calls == []

    client_case = FakeGitHubClient(data)
    first = sync_epic("O", "R", 40, client=client_case, hd_cache=tmp_path / "hd-case")
    second = sync_epic("o", "r", 40, client=client_case, hd_cache=tmp_path / "hd-case")
    assert first.action == "created"
    assert second.action == "noop"
    assert len(client_case.create_calls) == 1
    assert "<!-- llstack-status:v1 repo=o/r epic=40 -->" in client_case.comments[0]["body"]
    assert (tmp_path / "hd-case" / "epic-status-locks" / "o-r-epic-40.sync.lock").exists()


def test_review_fix_r2_worker_repo_state_session_and_issue_rules(tmp_path: Path) -> None:
    hd = tmp_path / "hd"
    write_worker(
        hd,
        "s1",
        "unknown",
        worker_meta(5000, cwd="cwd-unknown"),
        sidecars={"epic": "40", "issue": "42"},
    )
    write_worker(
        hd,
        "s1",
        "starting",
        worker_meta(5000, cwd="cwd-target", state="starting"),
        sidecars={"epic": "40", "issue": "42"},
    )
    write_worker(
        hd,
        "s1",
        "valid",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"cwd": "cwd-unknown", "epic": "040", "issue": "042"},
    )
    write_worker(
        hd,
        "s1",
        "badissue",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"epic": "40", "issue": "999"},
    )
    write_worker(
        hd,
        "s1",
        "branch42",
        worker_meta(5000, cwd="cwd-branch"),
        sidecars={"epic": "40"},
    )
    write_worker(
        hd,
        "s1",
        "badissue-no-epic",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"issue": "999"},
    )
    repos = {"cwd-target": "o/r", "cwd-branch": "o/r"}
    branches = {"cwd-target": "feat/42-work", "cwd-branch": "feat/42"}
    workers = discover_live_workers(
        "o",
        "r",
        40,
        {40, 42},
        hd_cache=hd,
        is_pid_alive_fn=lambda pid, _start: pid == 5000,
        resolve_repo_fn=lambda cwd: repos.get(cwd),
        resolve_branch_fn=lambda cwd: branches.get(cwd),
    )
    by_name = {w.name: w for w in workers}
    assert set(by_name) == {"valid", "badissue", "branch42"}
    assert by_name["valid"].issue == "42"
    assert by_name["badissue"].issue == ""
    assert by_name["branch42"].issue == "42"


def test_review_fix_r2_ps_liveness_without_proc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import epic_status as module

    monkeypatch.setattr(module, "_PROC_DIR", tmp_path / "no-proc")
    completed = subprocess.CompletedProcess(
        args=["ps"],
        returncode=0,
        stdout="S  Mon Jan  1 00:00:00 2002\n",
        stderr="",
    )
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: completed)
    assert not is_pid_alive(1234, "Mon Jan  1 00:00:00 2020")
    assert is_pid_alive(1234, "Mon Jan  1 00:00:00 2002")
    assert is_pid_alive(1234, None)


def test_review_fix_r2_watch_scopes_liveness_to_current_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import epic_status as module

    hd = tmp_path / "hd"
    write_worker(
        hd,
        "s_other",
        "other",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"epic": "40", "issue": "42"},
    )
    monkeypatch.setenv("HD_SESSION", "current")
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    monkeypatch.setattr(module, "resolve_repo_for_cwd", lambda cwd: "o/r")
    monkeypatch.setattr(module, "is_pid_alive", lambda pid, start: True)
    client = FakeGitHubClient(epic_data(40, "Epic", children=[top_node(42)]))
    sleeps: list[float] = []

    def sleep_fn(seconds: float) -> None:
        sleeps.append(seconds)
        raise AssertionError("watcher should not sleep for another session's worker")

    code = watch_epic(
        "o",
        "r",
        40,
        client=client,
        interval=10,
        hd_cache=hd,
        lock_dir=tmp_path / "locks",
        sleep_fn=sleep_fn,
    )
    assert code == 0
    assert sleeps == []
    assert len(client.create_calls) == 1


def test_review_fix_r3_concurrent_sync_creates_one_comment(tmp_path: Path) -> None:
    import threading

    data = epic_data(40, "Epic", children=[top_node(42)])

    class OverlapClient(FakeGitHubClient):
        def __init__(self, data: dict[str, Any]) -> None:
            super().__init__(data)
            self.active_fetches = 0
            self.overlap = False
            self.guard = threading.Lock()

        def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
            with self.guard:
                self.active_fetches += 1
                if self.active_fetches > 1:
                    self.overlap = True
            time.sleep(0.1)
            try:
                return super().fetch_epic(owner, repo, num)
            finally:
                with self.guard:
                    self.active_fetches -= 1

    client = OverlapClient(data)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / "hd")
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    assert not client.overlap
    assert len(client.create_calls) == 1
    assert (tmp_path / "hd" / "epic-status-locks" / "o-r-epic-40.sync.lock").exists()


def test_review_fix_r4_foreign_blocker_and_pr_matching() -> None:
    children = [
        top_node(42, state="CLOSED"),
        top_node(43, blocked_by=((42, "OPEN", "o/other"),)),
    ]
    markdown = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=children))
    assert "| #43 — Task 43 |" not in markdown

    prs = [
        open_pr(90, closing=((42, "o/other"),), ci="SUCCESS"),
        open_pr(91, closing=(), title="Revert; see #42", head="feature", ci="SUCCESS"),
    ]
    markdown_pr = render_epic_markdown(
        "o", "r", 40, epic_data(40, "Epic", children=[top_node(42)], prs=prs)
    )
    assert "`PR зелёный`" not in markdown_pr
    assert "`PR открыт`" not in markdown_pr
    assert "| #42 — Task 42 | `можно брать` |" in markdown_pr


def test_review_fix_r4_null_issue_best_effort_and_incomplete_page(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    client = FakeGitHubClient({"issue": None, "pullRequests": {"nodes": []}})
    code = main(
        ["sync", "--epic", "40", "--repo", "o/r", "--best-effort"],
        client=client,
        hd_cache=tmp_path / "hd",
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "epic_status: warning:" in captured.err
    assert client.create_calls == []

    data = epic_data(40, "Epic", children=[top_node(42)])
    data["issue"]["subIssues"]["pageInfo"] = {"hasNextPage": True, "endCursor": "C"}
    truncated = FakeGitHubClient(data)
    with pytest.raises(GitHubError, match="incomplete GraphQL page"):
        sync_epic("o", "r", 40, client=truncated, hd_cache=tmp_path / "hd2")
    assert truncated.create_calls == []


def test_review_fix_r5_pin_created_comment_and_warn_on_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = epic_data(40, "Epic", children=[top_node(42)])

    class PinClient(FakeGitHubClient):
        def __init__(self, data: dict[str, Any], *, fail: bool = False) -> None:
            super().__init__(data)
            self.fail = fail
            self.pin_calls: list[str] = []

        def create_comment(self, owner: str, repo: str, num: int, body: str) -> dict[str, Any]:
            result = super().create_comment(owner, repo, num, body)
            result["node_id"] = "IC_123"
            result["html_url"] = "https://github.com/o/r/issues/40#issuecomment-1"
            return result

        def pin_comment(self, node_id: str) -> bool:
            self.pin_calls.append(node_id)
            if self.fail:
                raise GitHubError("permission denied")
            return True

    client = PinClient(data)
    result = sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / "hd1")
    assert result.pinned is True
    assert result.comment_url == "https://github.com/o/r/issues/40#issuecomment-1"
    assert client.pin_calls == ["IC_123"]

    failing = PinClient(data, fail=True)
    result_fail = sync_epic("o", "r", 40, client=failing, hd_cache=tmp_path / "hd2")
    captured = capsys.readouterr()
    assert result_fail.action == "created"
    assert result_fail.pinned is False
    assert "could not pin it" in captured.err
    assert "https://github.com/o/r/issues/40#issuecomment-1" in captured.err


def test_review_fix_r6_multi_pr_ci_and_worker_percentage() -> None:
    prs = [
        open_pr(77, closing=(42,), ci="SUCCESS"),
        open_pr(78, closing=(42,), ci="FAILURE"),
    ]
    markdown = render_epic_markdown(
        "o", "r", 40, epic_data(40, "Epic", children=[top_node(42)], prs=prs)
    )
    assert "`PR открыт`" in markdown
    assert "PR #77 (SUCCESS)" in markdown
    assert "#78 (FAILURE)" in markdown

    worker_md = render_epic_markdown(
        "o",
        "r",
        40,
        epic_data(40, "Epic", children=[top_node(43)]),
        workers=[live_worker("w1", "43")],
    )
    assert "~50%" not in worker_md
    assert "`агент работает`" in worker_md
    assert "**в работе**" in worker_md


def test_review_fix_r6_blocked_anomaly_warning_without_active_row() -> None:
    children = [top_node(43, leaves=(leaf(430),), blocked_by=((99, "OPEN"),))]
    markdown = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=children))
    assert "> [!WARNING]" in markdown
    warning_section = markdown.split("> [!WARNING]", 1)[1]
    assert "#43" in warning_section
    assert "| #43 — Task 43 |" not in markdown


def test_review_fix_r6_markdown_cell_escaping_and_overflow() -> None:
    markdown = render_epic_markdown(
        "o", "r", 40, epic_data(40, "Epic", children=[top_node(42, title="A | B")])
    )
    assert "| #42 — A \\| B | `можно брать` | **0%** | — |" in markdown

    children = [top_node(n, title=f"Ready {n}") for n in range(1, 13)]
    children.append(top_node(99, title="Human task", labels=("ready-for-human",)))
    overflow = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=children))
    front = overflow.split("#### Активный фронт", 1)[1]
    above, details = front.split("<details>", 1)
    assert "#99" in above
    assert "#99" not in details
    assert "Ещё 1 задач активного фронта" in details
    assert "#12 — Ready 12" in details
    assert "свободных задач" not in overflow


def test_review_fix_r7_real_client_cli_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    import epic_status as module

    calls: list[tuple[list[str], str | None]] = []

    def fake_run_gh(args: list[str], *, input_text: str | None = None) -> str:
        calls.append((list(args), input_text))
        if args[:2] == ["api", "graphql"] and any("pinIssueComment" in arg for arg in args):
            return '{"data":{"pinIssueComment":{"issueComment":{"id":"IC_123"}}}}'
        if "--method" in args and "POST" in args:
            return '{"id": 35}'
        if "--method" in args and "PATCH" in args:
            return '{"id": 35}'
        return "[]"

    monkeypatch.setattr(module, "_run_gh", fake_run_gh)
    client = GitHubClient()
    assert client.list_comments("o", "r", 40) == []
    assert calls[-1][0] == ["api", "--paginate", "repos/o/r/issues/40/comments"]

    client.create_comment("o", "r", 40, "body")
    assert calls[-1][0] == [
        "api",
        "--method",
        "POST",
        "repos/o/r/issues/40/comments",
        "--input",
        "-",
    ]
    assert calls[-1][1] == json.dumps({"body": "body"})

    client.update_comment("o", "r", 35, "new")
    assert calls[-1][0] == [
        "api",
        "--method",
        "PATCH",
        "repos/o/r/issues/comments/35",
        "--input",
        "-",
    ]
    assert calls[-1][1] == json.dumps({"body": "new"})

    assert client.pin_comment("IC_123") is True
    pin_args = calls[-1][0]
    assert pin_args[:2] == ["api", "graphql"]
    assert any("pinIssueComment" in arg for arg in pin_args)
    assert any("issueCommentId" in arg for arg in pin_args)
    assert "id=IC_123" in pin_args


def test_review_fix_r7_fetch_epic_paginates(monkeypatch: pytest.MonkeyPatch) -> None:
    import epic_status as module

    def node(num: int) -> dict[str, Any]:
        return {
            "id": f"I_{num}",
            "number": num,
            "title": f"Task {num}",
            "state": "OPEN",
            "repository": {"nameWithOwner": "o/r"},
            "labels": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            "subIssuesSummary": {"total": 0, "completed": 0, "percentCompleted": 0},
            "blockedBy": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            "subIssues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
        }

    first_page = {
        "data": {
            "viewer": {"login": "me"},
            "repository": {
                "issue": {
                    "id": "I_40",
                    "number": 40,
                    "title": "Epic",
                    "state": "OPEN",
                    "url": "https://github.com/o/r/issues/40",
                    "labels": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [],
                    },
                    "subIssues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                        "nodes": [node(41)],
                    },
                },
                "pullRequests": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                },
            },
        }
    }
    second_page = {
        "data": {
            "repository": {
                "issue": {
                    "subIssues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [node(42)],
                    }
                }
            }
        }
    }
    calls: list[list[str]] = []

    def fake_run_gh(args: list[str], *, input_text: str | None = None) -> str:
        calls.append(list(args))
        if any(arg == "cursor=C1" for arg in args):
            return json.dumps(second_page)
        return json.dumps(first_page)

    monkeypatch.setattr(module, "_run_gh", fake_run_gh)
    repository = GitHubClient().fetch_epic("o", "r", 40)
    numbers = [item["number"] for item in repository["issue"]["subIssues"]["nodes"]]
    assert numbers == [41, 42]
    assert repository["viewer"] == {"login": "me"}
    assert len(calls) == 2
    assert any("cursor=C1" in args for args in calls)


def test_round2_r1_strict_owner_rejects_null_and_account_switch(tmp_path: Path) -> None:
    marker = "<!-- llstack-status:v1 repo=o/r epic=40 -->"
    data = epic_data(40, "Epic", children=[top_node(42)])
    data["viewer"] = {"login": "me"}

    null_author = FakeGitHubClient(data, [{"id": 7, "body": marker, "user": None}])
    with pytest.raises(GitHubError, match="not owned by trusted viewer"):
        sync_epic("o", "r", 40, client=null_author, hd_cache=tmp_path / "hd-null")
    assert null_author.update_calls == []
    assert null_author.create_calls == []

    owned = FakeGitHubClient(data, [{"id": 8, "body": marker, "user": {"login": "me"}}])
    switched = dict(data)
    switched["viewer"] = {"login": "other"}
    owned.data = switched
    with pytest.raises(GitHubError, match="not owned by trusted viewer"):
        sync_epic("o", "r", 40, client=owned, hd_cache=tmp_path / "hd-switch")
    assert owned.update_calls == []
    assert owned.create_calls == []


def test_round2_r2_stale_fetch_serialized_behind_sync_lock(tmp_path: Path) -> None:
    import threading

    old_data = epic_data(40, "Epic", children=[top_node(42, state="OPEN")])
    new_data = epic_data(40, "Epic", children=[top_node(42, state="CLOSED")])

    class StaleFetchClient(FakeGitHubClient):
        def __init__(self) -> None:
            super().__init__(old_data)
            self.final_in_write = threading.Event()
            self.release_final = threading.Event()
            self.final_done = threading.Event()
            self.guard = threading.Lock()

        def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
            with self.guard:
                self.fetch_calls += 1
            if threading.current_thread().name == "watcher":
                return new_data if self.final_done.is_set() else old_data
            return new_data

        def list_comments(self, owner: str, repo: str, num: int) -> list[dict[str, Any]]:
            if threading.current_thread().name == "final":
                self.final_in_write.set()
                self.release_final.wait(timeout=2)
            return super().list_comments(owner, repo, num)

        def create_comment(self, owner: str, repo: str, num: int, body: str) -> dict[str, Any]:
            result = super().create_comment(owner, repo, num, body)
            if threading.current_thread().name == "final":
                self.final_done.set()
            return result

        def update_comment(
            self, owner: str, repo: str, comment_id: int, body: str
        ) -> dict[str, Any]:
            result = super().update_comment(owner, repo, comment_id, body)
            if threading.current_thread().name == "final":
                self.final_done.set()
            return result

    client = StaleFetchClient()
    errors: list[BaseException] = []

    def run() -> None:
        try:
            sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / "hd")
        except BaseException as error:
            errors.append(error)

    final_thread = threading.Thread(target=run, name="final")
    final_thread.start()
    assert client.final_in_write.wait(timeout=2)
    watcher_thread = threading.Thread(target=run, name="watcher")
    watcher_thread.start()
    time.sleep(0.1)
    client.release_final.set()
    final_thread.join(timeout=5)
    watcher_thread.join(timeout=5)
    assert not errors
    assert len(client.create_calls) == 1
    assert len(client.update_calls) == 0
    body = client.comments[0]["body"]
    assert "1 из 1 задач (100%)" in body
    assert "0 из 1 задач (0%)" not in body


def test_round2_r2_watch_custom_lock_dir_shares_sync_lock(tmp_path: Path) -> None:
    import threading

    data = epic_data(40, "Epic", children=[top_node(42)])
    barrier = threading.Barrier(2, timeout=0.2)

    class SharedClient(FakeGitHubClient):
        def list_comments(self, owner: str, repo: str, num: int) -> list[dict[str, Any]]:
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait()
            return super().list_comments(owner, repo, num)

    client = SharedClient(data)
    hd_cache = tmp_path / "hd"
    lock_dir = tmp_path / "custom-locks"
    errors: list[BaseException] = []

    def run_watch() -> None:
        try:
            watch_epic(
                "o",
                "r",
                40,
                client=client,
                once=True,
                hd_cache=hd_cache,
                lock_dir=lock_dir,
                workers_fn=lambda: [],
            )
        except BaseException as error:
            errors.append(error)

    def run_sync() -> None:
        try:
            sync_epic("o", "r", 40, client=client, hd_cache=hd_cache)
        except BaseException as error:
            errors.append(error)

    threads = [threading.Thread(target=run_watch), threading.Thread(target=run_sync)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors
    assert len(client.create_calls) == 1
    assert (hd_cache / "epic-status-locks" / "o-r-epic-40.sync.lock").exists()
    assert (lock_dir / "o-r-epic-40.lock").exists()


def test_round2_r3_watch_no_session_exits_after_single_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import epic_status as module

    monkeypatch.delenv("HD_SESSION", raising=False)
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    hd = tmp_path / "hd"
    write_worker(
        hd,
        "s_other",
        "other",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"epic": "40", "issue": "42"},
    )
    monkeypatch.setattr(module, "resolve_repo_for_cwd", lambda cwd: "o/r")
    monkeypatch.setattr(module, "is_pid_alive", lambda pid, start: True)
    client = FakeGitHubClient(epic_data(40, "Epic", children=[top_node(42)]))
    sleeps: list[float] = []

    code = watch_epic(
        "o",
        "r",
        40,
        client=client,
        interval=10,
        hd_cache=hd,
        lock_dir=tmp_path / "locks",
        sleep_fn=sleeps.append,
    )
    captured = capsys.readouterr()
    assert code == 0
    assert sleeps == []
    assert len(client.create_calls) == 1
    assert "no active session env" in captured.err


def test_round2_r3_watch_final_sync_after_worker_dies_during_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import epic_status as module

    monkeypatch.setenv("HD_SESSION", "current")
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)
    hd = tmp_path / "hd"
    write_worker(
        hd,
        "s_current",
        "ends-during-post",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"epic": "40", "issue": "42"},
    )
    alive = [True]
    monkeypatch.setattr(module, "resolve_repo_for_cwd", lambda cwd: "o/r")
    monkeypatch.setattr(module, "is_pid_alive", lambda pid, start: alive[0])

    class DyingClient(FakeGitHubClient):
        def create_comment(self, owner: str, repo: str, num: int, body: str) -> dict[str, Any]:
            result = super().create_comment(owner, repo, num, body)
            alive[0] = False
            return result

    client = DyingClient(epic_data(40, "Epic", children=[top_node(42)]))
    sleeps: list[float] = []
    code = watch_epic(
        "o",
        "r",
        40,
        client=client,
        interval=10,
        hd_cache=hd,
        lock_dir=tmp_path / "locks",
        sleep_fn=sleeps.append,
    )
    assert code == 0
    assert sleeps == []
    assert len(client.create_calls) == 1
    assert len(client.update_calls) == 1
    assert "ends-during-post" not in client.comments[0]["body"]


def test_round2_r4_pagination_null_page_and_nullable_payloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import epic_status as module

    def node(num: int, *, labels: dict[str, Any] | None = None) -> dict[str, Any]:
        return {
            "id": f"I_{num}",
            "number": num,
            "title": f"Task {num}",
            "state": "OPEN",
            "repository": {"nameWithOwner": "o/r"},
            "labels": labels
            or {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            "subIssuesSummary": {"total": 0, "completed": 0, "percentCompleted": 0},
            "blockedBy": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
            "subIssues": {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": []},
        }

    first_page = {
        "data": {
            "viewer": {"login": "me"},
            "repository": {
                "issue": {
                    "id": "I_40",
                    "number": 40,
                    "title": "Epic",
                    "state": "OPEN",
                    "url": "https://github.com/o/r/issues/40",
                    "labels": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [],
                    },
                    "subIssues": {
                        "pageInfo": {"hasNextPage": True, "endCursor": "C1"},
                        "nodes": [node(41)],
                    },
                },
                "pullRequests": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [],
                },
            },
        }
    }
    null_second_page = {
        "data": {
            "repository": {
                "issue": {
                    "subIssues": {
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": None,
                    }
                }
            }
        }
    }

    def fake_null_page(args: list[str], *, input_text: str | None = None) -> str:
        if any(arg == "cursor=C1" for arg in args):
            return json.dumps(null_second_page)
        return json.dumps(first_page)

    monkeypatch.setattr(module, "_run_gh", fake_null_page)
    with pytest.raises(GitHubError, match="incomplete GraphQL page"):
        GitHubClient().fetch_epic("o", "r", 40)

    assert "id" in module.NODE_FIELDS

    labels_first = json.loads(json.dumps(first_page))
    labels_first["data"]["repository"]["issue"]["subIssues"]["pageInfo"] = {
        "hasNextPage": False,
        "endCursor": None,
    }
    child = node(
        41,
        labels={
            "pageInfo": {"hasNextPage": True, "endCursor": "L1"},
            "nodes": [{"name": "a"}],
        },
    )
    labels_first["data"]["repository"]["issue"]["subIssues"]["nodes"] = [child]
    labels_second = {
        "data": {
            "node": {
                "labels": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [{"name": "b"}],
                }
            }
        }
    }
    calls: list[list[str]] = []

    def fake_labels(args: list[str], *, input_text: str | None = None) -> str:
        calls.append(list(args))
        if any(arg == "cursor=L1" for arg in args):
            return json.dumps(labels_second)
        return json.dumps(labels_first)

    monkeypatch.setattr(module, "_run_gh", fake_labels)
    repository = GitHubClient().fetch_epic("o", "r", 40)
    labels = repository["issue"]["subIssues"]["nodes"][0]["labels"]["nodes"]
    assert [item["name"] for item in labels] == ["a", "b"]
    assert any("cursor=L1" in args for args in calls)

    pr_data = epic_data(40, "Epic", children=[top_node(42)], prs=[open_pr(99, closing=(42,))])
    pr_data["pullRequests"]["nodes"][0]["closingIssuesReferences"] = None
    pr_client = FakeGitHubClient(pr_data)
    code = main(
        ["sync", "--epic", "40", "--repo", "o/r", "--best-effort"],
        client=pr_client,
        hd_cache=tmp_path / "hd-pr",
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "epic_status: warning:" in captured.err
    assert pr_client.create_calls == []

    labels_data = epic_data(40, "Epic", children=[top_node(42)])
    labels_data["issue"]["labels"] = None
    labels_client = FakeGitHubClient(labels_data)
    code_labels = main(
        ["sync", "--epic", "40", "--repo", "o/r", "--best-effort"],
        client=labels_client,
        hd_cache=tmp_path / "hd-labels",
    )
    captured_labels = capsys.readouterr()
    assert code_labels == 0
    assert "epic_status: warning:" in captured_labels.err
    assert labels_client.create_calls == []


def test_round2_r5_pr_closing_repo_worker_filter_and_anomaly_ref(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import epic_status as module

    pr_markdown = render_epic_markdown(
        "o",
        "r",
        40,
        epic_data(
            40,
            "Epic",
            children=[top_node(42)],
            prs=[open_pr(99, closing=((42, "o/other"),), head="release-42-update")],
        ),
    )
    assert "| #42 — Task 42 | `можно брать` |" in pr_markdown
    assert "`PR зелёный`" not in pr_markdown

    foreign_child = top_node(42)
    foreign_child["repository"] = {"nameWithOwner": "o/other"}
    hd = tmp_path / "hd"
    write_worker(
        hd,
        "s1",
        "w",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"issue": "42"},
    )
    monkeypatch.setattr(module, "resolve_repo_for_cwd", lambda cwd: "o/r")
    monkeypatch.setattr(module, "is_pid_alive", lambda pid, start: True)
    client = FakeGitHubClient(epic_data(40, "Epic", children=[foreign_child]))
    result = sync_epic("o", "r", 40, client=client, hd_cache=hd)
    assert result.workers == ()
    body = client.comments[0]["body"]
    assert "o/other#42 — Task 42 | `можно брать`" in body
    assert "агент работает" not in body
    assert "Сейчас работают" not in body

    anomaly_child = top_node(42, leaves=(leaf(420),))
    anomaly_child["repository"] = {"nameWithOwner": "o/other"}
    anomaly_markdown = render_epic_markdown(
        "o", "r", 40, epic_data(40, "Epic", children=[anomaly_child])
    )
    warning_section = anomaly_markdown.split("> [!WARNING]", 1)[1]
    assert "**o/other#42**" in warning_section
    assert "**#42**" not in warning_section


def test_round2_r6_repin_existing_noop_and_turn_start_time(tmp_path: Path) -> None:
    import epic_status as module

    data = epic_data(40, "Epic", children=[top_node(42)])
    client = FakeGitHubClient(data)
    first = sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / "hd-pin")
    assert first.action == "created"
    client.comments[0]["node_id"] = "IC_1"
    client.is_pinned_result = False
    second = sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / "hd-pin")
    assert second.action == "noop"
    assert client.is_pinned_calls == ["IC_1"]
    assert client.pin_calls == ["IC_1"]
    assert client.update_calls == []

    started = 1700000000
    expected = datetime.fromtimestamp(started).astimezone().strftime("%H:%M")
    hd = tmp_path / "hd-turn"
    write_worker(
        hd,
        "s1",
        "w-turn",
        worker_meta(5000, cwd="cwd-target"),
        sidecars={"epic": "40", "issue": "42", "turn-start": str(started)},
    )
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(module, "resolve_repo_for_cwd", lambda cwd: "o/r")
        monkeypatch.setattr(module, "is_pid_alive", lambda pid, start: True)
        workers = discover_live_workers(
            "o",
            "r",
            40,
            {40, 42},
            hd_cache=hd,
            resolve_repo_fn=lambda cwd: "o/r",
            is_pid_alive_fn=lambda pid, start: True,
        )
        assert len(workers) == 1
        assert workers[0].started_at == started
        assert workers[0].session == "s1"

        turn_client = FakeGitHubClient(data)
        created = sync_epic("o", "r", 40, client=turn_client, hd_cache=hd)
        assert created.action == "created"
        assert f"**в работе** (с {expected})" in turn_client.comments[0]["body"]
        assert f"working (с {expected})" in turn_client.comments[0]["body"]
        noop = sync_epic("o", "r", 40, client=turn_client, hd_cache=hd)
        assert noop.action == "noop"
        assert len(turn_client.create_calls) == 1
        assert turn_client.update_calls == []
    finally:
        monkeypatch.undo()


def test_round2_r7_concurrency_detects_disabled_flock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    data = epic_data(40, "Epic", children=[top_node(42)])

    class OverlapClient(FakeGitHubClient):
        def __init__(self, data: dict[str, Any]) -> None:
            super().__init__(data)
            self.active = 0
            self.overlap = False
            self.guard = threading.Lock()

        def fetch_epic(self, owner: str, repo: str, num: int) -> dict[str, Any]:
            with self.guard:
                self.active += 1
                if self.active > 1:
                    self.overlap = True
            time.sleep(0.1)
            try:
                return super().fetch_epic(owner, repo, num)
            finally:
                with self.guard:
                    self.active -= 1

    def run_pair(name: str) -> tuple[bool, int]:
        client = OverlapClient(data)
        errors: list[BaseException] = []

        def run() -> None:
            try:
                sync_epic("o", "r", 40, client=client, hd_cache=tmp_path / name)
            except BaseException as error:
                errors.append(error)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        assert not errors
        return client.overlap, len(client.create_calls)

    overlap_real, creates_real = run_pair("hd-real")
    assert overlap_real is False
    assert creates_real == 1

    monkeypatch.setattr(fcntl, "flock", lambda fd, operation: None)
    overlap_broken, creates_broken = run_pair("hd-broken")
    assert overlap_broken or creates_broken != 1


def merged_pr(
    num: int,
    *,
    base: str = "epic/feature-x",
    head: str = "feat/102-contract",
    closing: tuple[Any, ...] = (),
) -> dict[str, Any]:
    refs: list[dict[str, Any]] = []
    for entry in closing:
        if isinstance(entry, tuple):
            ref_num, ref_repo = entry
            refs.append({"number": ref_num, "repository": {"nameWithOwner": ref_repo}})
        else:
            refs.append({"number": entry})
    return {
        "number": num,
        "title": f"PR {num}",
        "state": "MERGED",
        "baseRefName": base,
        "headRefName": head,
        "closingIssuesReferences": {"nodes": refs},
    }


def test_epic_branch_r1_worker_and_open_pr_outrank_blocked() -> None:
    children = [
        top_node(102),
        top_node(103, blocked_by=((102, "OPEN"),)),
    ]
    worker_md = render_epic_markdown(
        "o",
        "r",
        40,
        epic_data(40, "Epic", children=children),
        workers=[live_worker("workerA", "103")],
    )
    assert "class N2 inProgress" in worker_md
    assert "class N2 blocked" not in worker_md
    assert "| #103 — Task 103 | `агент работает` |" in worker_md

    pr_md = render_epic_markdown(
        "o",
        "r",
        40,
        epic_data(40, "Epic", children=children, prs=[open_pr(210, closing=(103,))]),
    )
    assert "class N2 inProgress" in pr_md
    assert "class N2 blocked" not in pr_md
    assert "| #103 — Task 103 | `PR зелёный` |" in pr_md


def test_epic_branch_r2_merged_epic_pr_marks_in_branch_and_unblocks() -> None:
    children = [
        top_node(102),
        top_node(103, blocked_by=((102, "OPEN"),)),
    ]
    data = epic_data(40, "Epic", children=children)
    data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-contract")]
    }
    markdown = render_epic_markdown("o", "r", 40, data)
    assert "1 из 2 задач (50%, в ветке: 1)" in markdown
    assert "class N1 readyClose" in markdown
    assert "class N2 ready" in markdown
    assert "class N2 blocked" not in markdown
    assert "| #102 — Task 102 | `в ветке` | **в ветке** | PR #200 → epic/feature-x |" in markdown
    assert "✅ **Волна 0** | `1/1`" in markdown
    assert "> [!WARNING]" not in markdown


def test_epic_branch_r3_merged_non_epic_pr_ignored() -> None:
    children = [
        top_node(102),
        top_node(103, blocked_by=((102, "OPEN"),)),
    ]
    data = epic_data(40, "Epic", children=children)
    data["mergedPullRequests"] = {"nodes": [merged_pr(200, base="main", head="feat/102-contract")]}
    markdown = render_epic_markdown("o", "r", 40, data)
    assert "0 из 2 задач (0%)" in markdown
    assert "`в ветке`" not in markdown
    assert "в ветке: 1" not in markdown
    assert "| #102 — Task 102 | `можно брать` |" in markdown
    assert "class N2 blocked" in markdown

    epic_data_same = epic_data(40, "Epic", children=children)
    epic_data_same["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-contract")]
    }
    epic_markdown = render_epic_markdown("o", "r", 40, epic_data_same)
    assert "class N1 readyClose" in epic_markdown


def test_epic_branch_r4_active_worker_wins_over_in_branch() -> None:
    children = [
        top_node(101),
        top_node(102, blocked_by=((101, "OPEN"),)),
        top_node(103, blocked_by=((102, "OPEN"),)),
    ]
    data = epic_data(40, "Epic", children=children)
    data["mergedPullRequests"] = {"nodes": [merged_pr(200)]}
    worker_md = render_epic_markdown("o", "r", 40, data, workers=[live_worker("workerFix", "102")])
    assert "class N2 inProgress" in worker_md
    assert "| #102 — Task 102 | `агент работает` |" in worker_md
    assert "| #102 — Task 102 | `в ветке` |" not in worker_md
    assert "в ветке: 1" not in worker_md

    pr_data = epic_data(
        40,
        "Epic",
        children=children,
        prs=[open_pr(201, closing=(102,))],
    )
    pr_data["mergedPullRequests"] = {"nodes": [merged_pr(200)]}
    pr_md = render_epic_markdown("o", "r", 40, pr_data)
    assert "class N2 inProgress" in pr_md
    assert "| #102 — Task 102 | `PR зелёный` |" in pr_md
    assert "| #102 — Task 102 | `в ветке` |" not in pr_md
    assert "в ветке: 1" not in pr_md


def test_epic_branch_r5_merged_pull_requests_payload_and_query(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import epic_status as module

    query = module.GRAPHQL_QUERY
    assert "mergedPullRequests:" in query
    merged_section = query.split("mergedPullRequests:", 1)[1]
    assert "pageInfo" not in merged_section
    assert "states: MERGED" in merged_section
    assert "baseRefName" in merged_section
    assert "headRefName" in merged_section

    omitted = render_epic_markdown("o", "r", 40, epic_data(40, "Epic", children=[top_node(42)]))
    assert "| #42 — Task 42 | `можно брать` |" in omitted

    data = epic_data(40, "Epic", children=[top_node(42)])
    data["mergedPullRequests"] = None
    client = FakeGitHubClient(data)
    code = main(
        ["sync", "--epic", "40", "--repo", "o/r", "--best-effort"],
        client=client,
        hd_cache=tmp_path / "hd",
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "epic_status: warning:" in captured.err
    assert "mergedPullRequests is null" in captured.err
    assert client.create_calls == []


def test_review_fix_r1_nested_leaf_in_branch_progress_and_unblock() -> None:
    children = [
        top_node(101, leaves=(leaf(100, "CLOSED"), leaf(102, "OPEN"))),
        top_node(103, blocked_by=((102, "OPEN"),)),
    ]
    data = epic_data(40, "Epic", children=children)
    data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-part")]
    }
    markdown = render_epic_markdown("o", "r", 40, data)
    assert "2 из 3 конечных подзадач (67%, в ветке: 1)" in markdown
    assert "class N1 readyClose" in markdown
    assert "class N2 ready" in markdown
    assert "class N2 blocked" not in markdown
    assert "EXT1" not in markdown
    assert "> [!WARNING]" not in markdown

    partial_children = [
        top_node(101, leaves=(leaf(100, "CLOSED"), leaf(102, "OPEN"), leaf(104, "OPEN"))),
        top_node(103, blocked_by=((101, "OPEN"),)),
    ]
    partial_data = epic_data(40, "Epic", children=partial_children)
    partial_data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-part")]
    }
    partial_markdown = render_epic_markdown("o", "r", 40, partial_data)
    assert "2/3" in partial_markdown
    assert "осталось: #104" in partial_markdown
    assert "осталось: #102" not in partial_markdown
    assert "· 2/3" in partial_markdown


def test_review_fix_r2_branch_issue_number_parser(tmp_path: Path) -> None:
    children = [
        top_node(49),
        top_node(50, blocked_by=((49, "OPEN"),)),
    ]
    data = epic_data(45, "Epic", children=children)
    data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/45-49")]
    }
    markdown = render_epic_markdown("o", "r", 45, data)
    assert "class N1 readyClose" in markdown
    assert "class N2 ready" in markdown

    prose_children = [
        top_node(3),
        top_node(4, blocked_by=((3, "OPEN"),)),
        top_node(102),
    ]
    prose_data = epic_data(40, "Epic", children=prose_children)
    prose_data["mergedPullRequests"] = {
        "nodes": [merged_pr(201, base="epic/feature-x", head="feat/102-python-3-support")]
    }
    prose_markdown = render_epic_markdown("o", "r", 40, prose_data)
    assert "class N3 readyClose" in prose_markdown
    assert "class N1 ready" in prose_markdown
    assert "class N1 readyClose" not in prose_markdown
    assert "class N2 blocked" in prose_markdown

    open_data = epic_data(
        40,
        "Epic",
        children=prose_children,
        prs=[open_pr(210, head="feat/102-python-3-support")],
    )
    open_markdown = render_epic_markdown("o", "r", 40, open_data)
    assert "class N3 inProgress" in open_markdown
    assert "class N1 ready" in open_markdown
    assert "class N2 blocked" in open_markdown

    hd_cache = tmp_path / "hd"
    write_worker(
        hd_cache,
        "s-branch",
        "branch-worker",
        worker_meta(5000),
        sidecars={"cwd": "cwd-target"},
    )
    workers = discover_live_workers(
        "acme",
        "widget",
        45,
        {45, 49, 50},
        hd_cache=hd_cache,
        is_pid_alive_fn=lambda pid, _start: pid == 5000,
        resolve_repo_fn=lambda cwd: "acme/widget" if cwd == "cwd-target" else None,
        resolve_branch_fn=lambda cwd: "feat/45-49" if cwd == "cwd-target" else None,
    )
    assert [worker.issue for worker in workers] == ["49"]


@pytest.mark.parametrize(
    "merged_node",
    [
        {},
        {
            "number": 200,
            "baseRefName": "epic/x",
            "headRefName": "feat/42",
            "closingIssuesReferences": {},
        },
        {
            "number": None,
            "baseRefName": "epic/x",
            "headRefName": "feat/42",
            "closingIssuesReferences": {"nodes": []},
        },
        {
            "number": 200,
            "baseRefName": "epic/x",
            "headRefName": "feat/42",
            "closingIssuesReferences": {"nodes": [{}]},
        },
    ],
)
def test_review_fix_r3_malformed_merged_prs_fail_closed(
    merged_node: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = epic_data(40, "Epic", children=[top_node(42)])
    data["mergedPullRequests"] = {"nodes": [merged_node]}
    client = FakeGitHubClient(data)
    code = main(
        ["sync", "--epic", "40", "--repo", "o/r", "--best-effort"],
        client=client,
        hd_cache=tmp_path / "hd",
    )
    captured = capsys.readouterr()
    assert code == 0
    assert "epic_status: warning:" in captured.err
    assert client.create_calls == []


def test_review_fix_r4_warning_excludes_in_branch_dependent() -> None:
    children = [
        top_node(101, leaves=(leaf(100, "CLOSED"),)),
        top_node(102, blocked_by=((101, "OPEN"),)),
    ]
    data = epic_data(40, "Epic", children=children)
    data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-work")]
    }
    markdown = render_epic_markdown("o", "r", 40, data)
    assert "> [!WARNING]" in markdown
    assert "держит #102" not in markdown


def test_review_fix_trap_bool_and_epic_prose_prefix() -> None:
    children = [top_node(3), top_node(4, blocked_by=((3, "OPEN"),))]
    data = epic_data(45, "Epic", children=children)
    data["mergedPullRequests"] = {
        "nodes": [merged_pr(202, base="epic/feature-x", head="feat/45-python-3")]
    }
    markdown = render_epic_markdown("o", "r", 45, data)
    assert "class N1 ready" in markdown
    assert "class N1 readyClose" not in markdown
    assert "| #3 — Task 3 | `можно брать` |" in markdown

    bool_data = epic_data(40, "Epic", children=[top_node(42)])
    bool_data["mergedPullRequests"] = {
        "nodes": [
            {
                "number": True,
                "baseRefName": "epic/x",
                "headRefName": "feat/42",
                "closingIssuesReferences": {"nodes": []},
            }
        ]
    }
    with pytest.raises(GitHubError):
        _validate_epic_data(bool_data, "o", "r", 40)


def test_review_fix_nested_leaf_active_work_suppresses_in_branch() -> None:
    children = [top_node(101, leaves=(leaf(100, "CLOSED"), leaf(102, "OPEN")))]
    data = epic_data(40, "Epic", children=children)
    data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-part")]
    }
    worker_markdown = render_epic_markdown(
        "o", "r", 40, data, workers=[live_worker("workerNested", "102")]
    )
    assert "| #101 — Task 101 | `агент работает` |" in worker_markdown
    assert "| #101 — Task 101 | `в ветке` |" not in worker_markdown

    pr_data = epic_data(
        40,
        "Epic",
        children=children,
        prs=[open_pr(210, closing=(102,))],
    )
    pr_data["mergedPullRequests"] = {
        "nodes": [merged_pr(200, base="epic/feature-x", head="feat/102-part")]
    }
    pr_markdown = render_epic_markdown("o", "r", 40, pr_data)
    assert "| #101 — Task 101 | `PR зелёный` |" in pr_markdown
    assert "| #101 — Task 101 | `в ветке` |" not in pr_markdown
