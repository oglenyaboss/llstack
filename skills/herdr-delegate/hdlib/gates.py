from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Union

from . import config, herdr, state
from .errors import HdError
from .locks import REVIEW_TIMEOUT_S, review_lock

Alive = Callable[[str], bool]
TreeRoot = Callable[[Union[str, Path]], Path]


def _read(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return default


def _read_int(path: Path, default: int = 0) -> int:
    value = _read(path)
    return int(value) if value.strip().isdigit() else default


def _cwd(run_dir: Path, name: str, cwd: str | Path | None) -> str | Path:
    return cwd if cwd is not None else (_read(run_dir / f"{name}.cwd") or os.getcwd())


def _role(run_dir: Path, name: str) -> str:
    return _read(run_dir / f"{name}.role", "unknown") or "unknown"


def check_tree_exclusivity(
    name: str,
    role: str,
    *,
    run_dir: str | Path,
    alive: Alive,
    cwd: str | Path | None = None,
    tree_root: TreeRoot = herdr.tree_root,
    status: Callable[[str], str] | None = None,
) -> str | None:
    directory = Path(run_dir)
    root = str(tree_root(_cwd(directory, name, cwd)))
    blockers: list[tuple[str, str]] = []
    for marker in sorted(directory.glob("*.ask-start")):
        other = marker.name[: -len(".ask-start")]
        other_role = _role(directory, other)
        ended = (directory / f"{other}.ask-end").exists()
        if other == name and not ended and alive(name):
            if status is not None and status(name) in ("idle", "done"):
                return (
                    f"cannot ask {role} {name}: previous ask is idle but unsettled in {root}; "
                    f"run 'hd wait {name}' before asking again"
                )
            return (
                f"cannot ask {role} {name}: active ask in {root}"
                f" ({name} ({other_role})); wait for it to finish"
            )
        if other == name or ended:
            continue
        other_cwd = _cwd(directory, other, None)
        if str(tree_root(other_cwd)) != root:
            continue
        if not alive(other):
            continue
        if role in config.EXCLUSIVE_TREE_ROLES or other_role in config.EXCLUSIVE_TREE_ROLES:
            blockers.append((other, other_role))
    if not blockers:
        return None
    joined = ", ".join(f"{other} ({other_role})" for other, other_role in blockers)
    if role == "worker":
        return (
            f"cannot ask worker {name}: active ask in {root} ({joined}); wait for it to"
            f" finish, or run {name} in its own git worktree (--cwd)"
        )
    if any(other_role == "worker" for _, other_role in blockers):
        return (
            f"cannot ask {role} {name}: active worker in {root} ({joined}); wait for it to"
            " finish, or run the worker in its own git worktree (--cwd)"
        )
    if role == "designer":
        return (
            f"cannot ask designer {name}: active ask in {root} ({joined}); wait for it to"
            f" finish, or run {name} in its own git worktree (--cwd)"
        )
    return (
        f"cannot ask {role} {name}: active designer in {root} ({joined}); wait for it to"
        " finish, or run the designer in its own git worktree (--cwd)"
    )


def run_concurrent(
    name: str,
    *,
    run_dir: str | Path,
    alive: Alive,
    cwd: str | Path | None = None,
    tree_root: TreeRoot = herdr.tree_root,
) -> list[str]:
    directory = Path(run_dir)
    marker = directory / f"{name}.concurrent"
    marker.unlink(missing_ok=True)
    root = str(tree_root(_cwd(directory, name, cwd)))
    start = _read_int(directory / f"{name}.ask-start")
    others: list[str] = []
    for other_marker in sorted(directory.glob("*.ask-start")):
        other = other_marker.name[: -len(".ask-start")]
        if other == name:
            continue
        if str(tree_root(_cwd(directory, other, None))) != root:
            continue
        end_file = directory / f"{other}.ask-end"
        if end_file.exists():
            if _read_int(end_file) < start:
                continue
        elif not alive(other):
            continue
        others.append(other)
    if others:
        marker.write_text("".join(f"{other}\n" for other in others), encoding="utf-8")
    return others


@dataclass(frozen=True)
class ReviewAsk:
    id: str
    rd: str
    root: str
    branch: str
    head: str
    model: str
    name: str
    target: str

    def as_line(self) -> str:
        return json.dumps(
            {
                "id": self.id,
                "rd": self.rd,
                "root": self.root,
                "branch": self.branch,
                "head": self.head,
                "model": self.model,
                "name": self.name,
                "target": self.target,
            },
            separators=(",", ":"),
        )


def _ledger(run_root: Path) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    try:
        text = (run_root / "reviews.jsonl").read_text(encoding="utf-8")
    except OSError:
        return records
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            records.append({str(key): item for key, item in value.items()})
    return records


def _field(record: dict[str, object], key: str) -> str:
    value = record.get(key)
    return value if isinstance(value, str) else ""


def _done_model(run_root: Path, review_id: str) -> str | None:
    target = run_root / "review-done" / review_id
    return _read(target) if target.is_file() else None


def check_review_gate(
    name: str,
    root: str,
    branch: str,
    head: str,
    raw_model: str,
    *,
    run_root: str | Path,
    alive: Alive,
) -> str | None:
    directory = Path(run_root)
    model = state.normalize_model(raw_model)
    heads: list[str] = []
    head_reviewers: dict[str, str] = {}
    for record in _ledger(directory):
        if _field(record, "root") != root or _field(record, "branch") != branch:
            continue
        review_id = _field(record, "id")
        previous_rd = Path(_field(record, "rd"))
        previous_head = _field(record, "head")
        previous_model = _field(record, "model")
        previous_name = _field(record, "name")
        if _read(previous_rd / f"{previous_name}.slot") == "skeptic":
            continue
        previous_target = _field(record, "target")
        done_model = _done_model(directory, review_id)
        if done_model is not None:
            previous_model = done_model
        else:
            active_id = _read(previous_rd / f"{previous_name}.review-id")
            active = (
                active_id == review_id
                and not (previous_rd / f"{previous_name}.ask-end").exists()
                and alive(previous_target)
            )
            if not active:
                continue
        if previous_head == head and previous_model == model:
            return (
                f"cannot ask reviewer {name}: model {model} already reviewed {root} at"
                f" {head[:8]} (by {previous_name})"
            )
        if previous_head not in heads:
            heads.append(previous_head)
        head_reviewers.setdefault(previous_head, previous_name)
    if (not heads or head != heads[0]) and head in head_reviewers:
        reviewer = head_reviewers[head]
        return (
            f"cannot ask reviewer {name}: re-review of {root} at {head[:8]} already"
            f" reviewed by {reviewer}; one reviewer per re-review round"
        )
    if head not in heads and len(heads) >= 2:
        joined = ", ".join(value[:8] for value in heads)
        return (
            f"cannot ask reviewer {name}: {root} ({branch}) already has"
            f" {len(heads)} review rounds ({joined})"
        )
    return None


def record_review_ask(
    name: str,
    root: str,
    branch: str,
    head: str,
    raw_model: str,
    *,
    run_dir: str | Path,
    run_root: str | Path,
    target: str | None = None,
    now: float | None = None,
    gate: Callable[[], str | None] | None = None,
    callback: Callable[[ReviewAsk], None] | None = None,
    lock_timeout_s: float = REVIEW_TIMEOUT_S,
) -> ReviewAsk:
    directory = Path(run_root)
    directory.mkdir(parents=True, exist_ok=True)
    run_dir_path = Path(run_dir)
    with review_lock(directory, timeout_s=lock_timeout_s):
        if gate is not None:
            refusal = gate()
            if refusal:
                raise HdError(refusal)
        run_dir_path.mkdir(parents=True, exist_ok=True)
        seq = _read_int(directory / "review-seq") + 1
        (directory / "review-seq").write_text(f"{seq}\n", encoding="utf-8")
        review_id = f"r{seq}"
        record = ReviewAsk(
            id=review_id,
            rd=str(run_dir_path),
            root=root,
            branch=branch,
            head=head,
            model=state.normalize_model(raw_model),
            name=name,
            target=target if target is not None else state.agent_target(name),
        )
        with (directory / "reviews.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(record.as_line() + "\n")
        (run_dir_path / f"{name}.review-id").write_text(f"{review_id}\n", encoding="utf-8")
        started = int(time.time() if now is None else now)
        (run_dir_path / f"{name}.ask-start").write_text(f"{started}\n", encoding="utf-8")
        (run_dir_path / f"{name}.ask-end").unlink(missing_ok=True)
        if callback is not None:
            callback(record)
    return record


def record_review_done(review_id: str, model: str, *, run_root: str | Path) -> Path:
    directory = Path(run_root) / "review-done"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / review_id
    target.write_text(f"{state.normalize_model(model)}\n", encoding="utf-8")
    return target
