from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import env
from .errors import HdError
from .herdr import HerdrClient, _git
from .locks import FileLock

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")


def validate_name(name: str) -> None:
    if not NAME.fullmatch(name) or ".." in name or name.endswith(".lock"):
        raise HdError(f"invalid worktree name: {name}")


def git(directory: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    return _git(None, directory, *args)


def checked(directory: str | Path, *args: str) -> str:
    result = git(directory, *args)
    if result.returncode:
        raise HdError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def worktrees(directory: str | Path) -> list[dict[str, str]]:
    result = checked(directory, "worktree", "list", "--porcelain", "-z")
    rows: list[dict[str, str]] = []
    row: dict[str, str] = {}
    for item in result.split("\0"):
        if not item:
            if row:
                rows.append(row)
                row = {}
            continue
        key, _, value = item.partition(" ")
        row[key] = value
    if row:
        rows.append(row)
    if not rows or "bare" in rows[0]:
        raise HdError("bare repositories are not supported")
    return rows


def main_root_and_common_dir(directory: str | Path = ".") -> tuple[Path, Path]:
    rows = worktrees(directory)
    main = Path(os.path.realpath(rows[0]["worktree"]))
    common = checked(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return main, Path(os.path.realpath(common))


def current_branch(directory: str | Path) -> str:
    result = git(directory, "symbolic-ref", "--quiet", "--short", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else "detached"


def worktree_env(directory: str | Path = ".") -> dict[str, str]:
    main, common = main_root_and_common_dir(directory)
    return {"HD_MAIN_ROOT": str(main), "HD_GIT_COMMON_DIR": str(common)}


def registry_lock(common: Path) -> FileLock:
    return FileLock(common / "hd-wt" / ".registry.flock", "worktree registry busy", 30)


def entry_lock(common: Path, name: str) -> FileLock:
    validate_name(name)
    return FileLock(common / "hd-wt" / f"{name}.flock", f"worktree {name} is busy", 0)


def load_entry(common: Path, name: str) -> dict[str, Any] | None:
    validate_name(name)
    try:
        data: Any = json.loads((common / "hd-wt" / f"{name}.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise HdError(f"invalid worktree metadata for {name}: {error}") from None
    if (
        not isinstance(data, dict)
        or data.get("name") != name
        or not isinstance(data.get("id"), str)
        or not data["id"]
        or not isinstance(data.get("path"), str)
        or not os.path.isabs(data["path"])
        or not isinstance(data.get("slot"), int)
        or isinstance(data["slot"], bool)
        or data["slot"] < 1
        or "git_dir" not in data
        or (data["git_dir"] is not None and not isinstance(data["git_dir"], str))
        or "created_branch" not in data
        or (data["created_branch"] is not None and not isinstance(data["created_branch"], str))
        or not isinstance(data.get("previous_paths", []), list)
        or any(
            not isinstance(path, str) or not os.path.isabs(path)
            for path in data.get("previous_paths", [])
        )
        or data.get("status") not in ("creating", "ready", "setup_failed", "removing")
    ):
        raise HdError(f"invalid worktree metadata for {name}")
    return data


def save_entry(common: Path, entry: dict[str, Any]) -> None:
    name = entry["name"]
    validate_name(name)
    directory = common / "hd-wt"
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        temp.write_text(json.dumps(entry, separators=(",", ":")) + "\n", encoding="utf-8")
        os.replace(temp, directory / f"{name}.json")
    finally:
        temp.unlink(missing_ok=True)


def _git_dir(path: str | Path) -> str | None:
    result = git(path, "rev-parse", "--path-format=absolute", "--git-dir")
    return os.path.realpath(result.stdout.strip()) if result.returncode == 0 else None


def _identity(git_dir: str | None) -> str:
    if not git_dir:
        return ""
    try:
        return (Path(git_dir) / "hd-wt-id").read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _active(rows: list[dict[str, str]]) -> dict[str, tuple[str, str]]:
    found: dict[str, tuple[str, str]] = {}
    for row in rows:
        path = os.path.realpath(row["worktree"])
        gd = _git_dir(path)
        token = _identity(gd)
        if token and gd:
            found[token] = (path, gd)
    return found


def _entries(common: Path) -> list[dict[str, Any]]:
    directory = common / "hd-wt"
    entries = []
    for file in sorted(directory.glob("*.json")):
        entry = load_entry(common, file.stem)
        if entry is not None:
            entries.append(entry)
    return entries


def reconcile(
    common: Path, rows: list[dict[str, str]], *, prune: bool = True
) -> list[dict[str, Any]]:
    active = _active(rows)
    entries = _entries(common)
    retained = []
    for entry in entries:
        lock = entry_lock(common, entry["name"])
        try:
            lock.acquire()
        except HdError:
            retained.append(entry)
            continue
        try:
            match = active.get(entry["id"])
            if match:
                path, gd = match
                if entry["path"] != path or entry.get("git_dir") != gd:
                    if entry["path"] != path:
                        entry["previous_paths"] = list(
                            dict.fromkeys([*entry.get("previous_paths", []), entry["path"]])
                        )
                    entry["path"], entry["git_dir"] = path, gd
                    save_entry(common, entry)
            elif prune and not os.path.lexists(entry["path"]):
                (common / "hd-wt" / f"{entry['name']}.json").unlink()
                continue
            retained.append(entry)
        finally:
            lock.release()
    return retained


def cmd_create(name: str, *, base: str | None, branch: str | None, path: str | None) -> str:
    validate_name(name)
    main, common = main_root_and_common_dir()
    target = os.path.realpath(
        path if path is not None else env.home() / ".herdr" / "worktrees" / main.name / name
    )
    chosen = branch if branch is not None else name
    if git(Path.cwd(), "check-ref-format", "--branch", chosen).returncode:
        raise HdError(f"invalid branch: {chosen}")
    exists = git(main, "show-ref", "--verify", "--quiet", f"refs/heads/{chosen}").returncode == 0
    if exists and base is not None:
        raise HdError(f"branch {chosen} already exists with --base")
    start = (
        checked(
            Path.cwd() if base is not None else main,
            "rev-parse",
            "--verify",
            f"{base or 'HEAD'}^{{commit}}",
        )
        if not exists
        else ""
    )
    registry = registry_lock(common)
    registry.acquire()
    lock = entry_lock(common, name)
    entry: dict[str, Any] | None = None
    try:
        rows = worktrees(main)
        entries = reconcile(common, rows)
        if any(e["name"] == name for e in entries):
            raise HdError(f"worktree {name} already exists")
        if (
            os.path.lexists(target)
            or any(os.path.realpath(r["worktree"]) == target for r in rows)
            or any(e["path"] == target for e in entries)
        ):
            raise HdError(f"worktree path already exists: {target}")
        used = {e["slot"] for e in entries}
        slot = 1
        while slot in used:
            slot += 1
        lock.acquire()
        entry = {
            "name": name,
            "id": uuid.uuid4().hex,
            "slot": slot,
            "path": target,
            "git_dir": None,
            "created_branch": None if exists else chosen,
            "status": "creating",
        }
        save_entry(common, entry)
    except BaseException:
        lock.release()
        raise
    finally:
        registry.release()
    try:
        args = ["worktree", "add", "--quiet"]
        args += [target, chosen] if exists else ["-b", chosen, target, start]
        result = git(main, *args)
        if result.returncode:
            if not any(os.path.realpath(r["worktree"]) == target for r in worktrees(main)):
                registry.acquire()
                try:
                    (common / "hd-wt" / f"{name}.json").unlink(missing_ok=True)
                finally:
                    registry.release()
            raise HdError(result.stderr.strip() or "git worktree add failed")
        gd = _git_dir(target)
        if gd is None:
            raise HdError(f"cannot resolve git directory for {target}")
        (Path(gd) / "hd-wt-id").write_text(entry["id"] + "\n", encoding="utf-8")
        entry["git_dir"], entry["status"] = gd, "ready"
        save_entry(common, entry)
        return target
    finally:
        lock.release()


def endpoint() -> str:
    return json.dumps(
        [os.environ.get("HERDR_SESSION", ""), os.environ.get("HERDR_SOCKET", "")],
        separators=(",", ":"),
    )


def _read(file: Path) -> str:
    try:
        return file.read_text(encoding="utf-8").rstrip("\n")
    except OSError:
        return ""


def _inside(path: str, root: str) -> bool:
    try:
        return os.path.commonpath(
            (os.path.realpath(path), os.path.realpath(root))
        ) == os.path.realpath(root)
    except ValueError:
        return False


def _probe(directory: Path, name: str, client: HerdrClient) -> str:
    saved = _read(directory / f"{name}.herdr-endpoint")
    if saved != endpoint():
        return "unknown"
    pane = _read(directory / f"{name}.pane") or _read(directory / f"{name}.zcode" / "pane")
    target = _read(directory / f"{name}.target")
    if not pane and not target:
        return "unknown"
    unknown = False
    for kind, value in (("pane", pane), ("agent", target)):
        if not value:
            continue
        try:
            result = (
                client.pane_get(value, timeout=5)
                if kind == "pane"
                else client.agent_get(value, timeout=5)
            )
            if result.returncode == 0:
                return "alive"
            payload: Any = json.loads(result.stderr or result.stdout)
            code = (
                payload.get("error", {}).get("code")
                if isinstance(payload, dict) and isinstance(payload.get("error"), dict)
                else None
            )
            if code not in ("agent_not_found", "pane_not_found"):
                unknown = True
        except Exception:
            unknown = True
    return "unknown" if unknown else "dead"


def agents(
    entry: dict[str, Any], client: HerdrClient, *, current: bool = False
) -> list[tuple[str, str]]:
    root = env.run_root()
    if not root.is_dir():
        return []
    directories = [env.run_dir()] if current else [p for p in root.iterdir() if p.is_dir()]
    result = []
    paths = [entry["path"], *entry.get("previous_paths", [])]
    for directory in directories:
        names = {p.name[:-5] for p in directory.glob("*.role")} | {
            p.name[:-10]
            for p in directory.glob("*.ask-start")
            if not (directory / (p.name[:-10] + ".ask-end")).exists()
        }
        for name in sorted(names):
            cwd = _read(directory / f"{name}.cwd")
            if cwd and any(_inside(cwd, path) for path in paths):
                status = _probe(directory, name, client)
                if status != "dead":
                    result.append((name, status))
    return result


def cmd_ls(*, client: HerdrClient) -> str:
    main, common = main_root_and_common_dir()
    registry = registry_lock(common)
    registry.acquire()
    try:
        rows = worktrees(main)
        entries = reconcile(common, rows)
        by_id = {e["id"]: e for e in entries}
        lines = []
        for row in rows:
            path = os.path.realpath(row["worktree"])
            entry = by_id.get(_identity(_git_dir(path)))
            branch = row.get("branch", "").removeprefix("refs/heads/") or "detached"
            owners = agents(entry or {"path": path}, client, current=True)
            lines.append(
                "\t".join(
                    (
                        str(entry["name"]) if entry else "-",
                        str(entry["slot"]) if entry else "-",
                        str(entry["status"]) if entry else "-",
                        branch,
                        path,
                        ",".join(name for name, status in owners if status == "alive") or "-",
                    )
                )
            )
        return "\n".join(lines)
    finally:
        registry.release()


def cmd_rm(name: str, *, force: bool, delete_branch: bool, client: HerdrClient) -> str:
    validate_name(name)
    main, common = main_root_and_common_dir()
    lock = entry_lock(common, name)
    lock.acquire()
    try:
        entry = load_entry(common, name)
        if entry is None:
            raise HdError(f"unknown worktree {name}")
        rows = worktrees(main)
        match = _active(rows).get(entry["id"])
        if match:
            path, gd = match
            if entry["path"] != path:
                entry["previous_paths"] = list(
                    dict.fromkeys([*entry.get("previous_paths", []), entry["path"]])
                )
                entry["path"], entry["git_dir"] = path, gd
        elif (
            force
            and entry["status"] in ("creating", "setup_failed", "removing")
            and not os.path.lexists(entry["path"])
            and not any(os.path.realpath(row["worktree"]) == entry["path"] for row in rows)
        ):
            path = entry["path"]
        else:
            raise HdError(f"worktree {name} identity mismatch")
        owners = agents(entry, client)
        if owners:
            raise HdError(
                f"worktree {name} busy: "
                + ", ".join(f"{agent} ({status})" for agent, status in owners)
            )
        if entry["status"] != "ready" and not force:
            raise HdError(f"worktree {name} needs --force recovery")
        if match and not force and checked(path, "status", "--porcelain"):
            raise HdError(f"worktree {name} is dirty")
        branch = entry.get("created_branch")
        if delete_branch:
            if not isinstance(branch, str) or not branch:
                raise HdError("worktree did not create a branch")
            branch_ref = f"refs/heads/{branch}"
            if git(main, "show-ref", "--verify", "--quiet", branch_ref).returncode:
                raise HdError(f"branch {branch} no longer exists")
            if any(
                row.get("branch") == branch_ref and os.path.realpath(row["worktree"]) != path
                for row in rows
            ):
                raise HdError(f"branch {branch} is checked out elsewhere")
            if (
                not force
                and git(main, "merge-base", "--is-ancestor", branch_ref, "HEAD").returncode != 0
            ):
                raise HdError(f"branch {branch} is not merged into main HEAD")
        if match:
            entry["status"] = "removing"
            save_entry(common, entry)
            checked(main, "worktree", "remove", *(["--force"] if force else []), path)
        registry = registry_lock(common)
        registry.acquire()
        try:
            (common / "hd-wt" / f"{name}.json").unlink(missing_ok=True)
        finally:
            registry.release()
        if delete_branch and isinstance(branch, str):
            checked(main, "branch", "-D", branch)
        return ""
    finally:
        lock.release()


def resolve_worktree(cwd: str | Path) -> tuple[Path, dict[str, Any]] | None:
    directory = Path(cwd)
    if not directory.is_dir():
        return None
    result = git(directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if result.returncode:
        return None
    common = Path(os.path.realpath(result.stdout.strip()))
    for entry in _entries(common):
        if any(
            _inside(str(directory), path)
            for path in [entry["path"], *entry.get("previous_paths", [])]
        ):
            return common, entry
        gd = _git_dir(directory)
        if gd and _identity(gd) == entry["id"]:
            return common, entry
    return None


@contextmanager
def admission(cwd: str | Path) -> Iterator[None]:
    found = resolve_worktree(cwd)
    if found is None:
        yield
        return
    common, before = found
    lock = entry_lock(common, before["name"])
    lock.acquire()
    try:
        entry = load_entry(common, before["name"])
        gd = _git_dir(cwd)
        if (
            not entry
            or entry["id"] != before["id"]
            or entry["status"] != "ready"
            or _identity(gd) != entry["id"]
        ):
            raise HdError(f"worktree {before['name']} is not ready or identity changed")
        yield
    finally:
        lock.release()
