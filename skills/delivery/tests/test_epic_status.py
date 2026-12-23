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
    client_trust = FakeGitHubClient(data_viewer, [other, own])
    result_trust = sync_epic("o", "r", 40, client=client_trust, hd_cache=tmp_path / "hd-trust")
    assert result_trust.action == "updated"
    assert result_trust.comment_id == 9
    assert client_trust.comments[0]["body"] == marker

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
    barrier = threading.Barrier(2, timeout=0.2)

    class BarrierClient(FakeGitHubClient):
        def list_comments(self, owner: str, repo: str, num: int) -> list[dict[str, Any]]:
            with contextlib.suppress(threading.BrokenBarrierError):
                barrier.wait()
            return super().list_comments(owner, repo, num)

    client = BarrierClient(data)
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
