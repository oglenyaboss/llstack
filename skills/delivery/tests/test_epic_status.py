from __future__ import annotations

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


def leaf(num: int, state: str = "CLOSED", title: str | None = None) -> dict[str, Any]:
    return {"number": num, "title": title or f"leaf {num}", "state": state}


def top_node(
    num: int,
    title: str | None = None,
    *,
    state: str = "OPEN",
    labels: tuple[str, ...] = (),
    leaves: tuple[dict[str, Any], ...] = (),
    blocked_by: tuple[tuple[int, str], ...] = (),
    assignees: tuple[str, ...] = (),
) -> dict[str, Any]:
    done = sum(1 for item in leaves if item["state"] == "CLOSED")
    total = len(leaves)
    return {
        "number": num,
        "title": title or f"Task {num}",
        "state": state,
        "labels": {"nodes": [{"name": name} for name in labels]},
        "assignees": {"nodes": [{"login": login} for login in assignees]},
        "subIssuesSummary": {"total": total, "completed": done, "percentCompleted": 0},
        "blockedBy": {"nodes": [{"number": n, "state": s} for n, s in blocked_by]},
        "subIssues": {"nodes": [dict(item) for item in leaves]},
    }


def open_pr(
    num: int,
    *,
    closing: tuple[int, ...] = (),
    draft: bool = False,
    ci: str | None = "SUCCESS",
    head: str = "feature",
) -> dict[str, Any]:
    rollup = {"state": ci} if ci is not None else None
    return {
        "number": num,
        "title": f"PR {num}",
        "state": "OPEN",
        "isDraft": draft,
        "headRefName": head,
        "baseRefName": "main",
        "closingIssuesReferences": {"nodes": [{"number": n} for n in closing]},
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
