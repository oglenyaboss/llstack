from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import date
from pathlib import Path
from typing import Any

from . import env
from .errors import HdError
from .herdr import HerdrClient, _git, git_toplevel
from .locks import FileLock

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*\Z")
HOOK_TIMEOUT_S = 600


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


def require_non_primary_worktree(directory: str | Path) -> Path:
    message = (
        "designer requires a registered non-primary git worktree "
        f"(got {directory}); spawn with --wt <name> or --cwd <linked worktree>"
    )
    try:
        rows = worktrees(directory)
        top_raw = checked(directory, "rev-parse", "--show-toplevel")
    except HdError as error:
        raise HdError(f"{message}: {error}") from error
    top = Path(os.path.realpath(top_raw))
    main_root = Path(os.path.realpath(rows[0]["worktree"]))
    if top == main_root:
        raise HdError(message)
    if any(top == Path(os.path.realpath(row["worktree"])) for row in rows[1:]):
        return top
    raise HdError(message)


def current_branch(directory: str | Path) -> str:
    result = git(directory, "symbolic-ref", "--quiet", "--short", "HEAD")
    return result.stdout.strip() if result.returncode == 0 else "detached"


def worktree_env(directory: str | Path = ".") -> dict[str, str]:
    found = _enclosing_worktrees(directory)
    if not found:
        return {}
    _, entry, root = found[0]
    if entry["status"] != "ready" or _identity(_git_dir(root)) != entry["id"]:
        return {}
    main, _ = main_root_and_common_dir(root)
    return hook_env(main, {**entry, "path": str(root)})


def hook_env(main: Path, entry: dict[str, Any]) -> dict[str, str]:
    path = os.path.realpath(entry["path"])
    branch = git(path, "symbolic-ref", "--short", "-q", "HEAD")
    return {
        "HD_MAIN_ROOT": str(main),
        "HD_WORKTREE_PATH": path,
        "HD_WORKTREE_NAME": entry["name"],
        "HD_WORKTREE_BRANCH": branch.stdout.strip() if branch.returncode == 0 else "",
        "HD_WORKTREE_SLOT": str(entry["slot"]),
    }


def _process_info(pid: int) -> tuple[str, int, int, str] | None:
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text()
        fields = stat[stat.rfind(")") + 2 :].split()
        return fields[0], int(fields[2]), int(fields[3]), fields[19]
    except (OSError, ValueError, IndexError):
        return None


def _proc_available() -> bool:
    return Path("/proc/sys/kernel/random/boot_id").is_file()


def _ps(*args: str) -> str | None:
    try:
        result = subprocess.run(
            ["ps", *args],
            capture_output=True,
            text=True,
            env={**os.environ, "LC_ALL": "C"},
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def _hook_identity(pid: int) -> list[str] | None:
    try:
        if os.getpgid(pid) != pid or os.getsid(pid) != pid:
            return None
    except OSError:
        return None
    if _proc_available():
        info = _process_info(pid)
        try:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            return None
        if not info or info[1:3] != (pid, pid) or not boot:
            return None
        return [boot, info[3]]
    output = _ps("-p", str(pid), "-o", "lstart=")
    if output is None:
        return None
    start = " ".join(output.split())
    if not re.fullmatch(
        r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun) "
        r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec) "
        r"(?:[1-9]|[12][0-9]|3[01]) (?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9] [0-9]{4}",
        start,
    ):
        return None
    weekday, month, day, _, year = start.split()
    try:
        observed = date(
            int(year),
            (
                ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
            ).index(month)
            + 1,
            int(day),
        )
    except ValueError:
        return None
    if ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][observed.weekday()] != weekday:
        return None
    try:
        if os.getpgid(pid) != pid or os.getsid(pid) != pid:
            return None
    except OSError:
        return None
    return ["ps", start]


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    found = False
    if _proc_available():
        try:
            for item in Path("/proc").iterdir():
                if item.name.isdigit():
                    info = _process_info(int(item.name))
                    if info and info[1] == pgid:
                        found = True
                        if info[0] != "Z":
                            return True
        except OSError:
            return True
    else:
        output = _ps("-A", "-o", "pgid=", "-o", "stat=")
        if output is None:
            return True
        for line in output.splitlines():
            fields = line.split()
            if len(fields) != 2 or not fields[0].isdigit() or not fields[1]:
                return True
            if int(fields[0]) == pgid:
                found = True
                if not fields[1].startswith("Z"):
                    return True
    return not found


def _wait_group(pgid: int) -> None:
    deadline = time.monotonic() + 5
    while _group_alive(pgid):
        if time.monotonic() >= deadline:
            raise HdError("hook process group did not terminate")
        time.sleep(0.02)


def recover_hook(common: Path, entry: dict[str, Any], *, terminate: bool) -> None:
    pgid = entry.get("hook_pgid")
    if pgid is None:
        return
    if (
        not isinstance(pgid, int)
        or isinstance(pgid, bool)
        or pgid <= 1
        or pgid > 2147483647
        or pgid == os.getpgrp()
    ):
        raise HdError("unsafe recorded hook process group; manual recovery required")
    if _group_alive(pgid):
        if not terminate:
            raise HdError("hook process group is still alive; use --force recovery")
        identity = _hook_identity(pgid)
        if not identity or entry.get("hook_identity") != identity:
            raise HdError("cannot safely identify hook process group; manual recovery required")
        os.killpg(pgid, signal.SIGKILL)
        _wait_group(pgid)
    entry.pop("hook_pgid", None)
    entry.pop("hook_identity", None)
    save_entry(common, entry)


def run_hook(main: Path, common: Path, entry: dict[str, Any], kind: str) -> None:
    hook = Path(entry["path"]) / ".llstack" / f"wt-{kind}"
    if not hook.is_file():
        return
    if not os.access(hook, os.X_OK):
        raise HdError(f"{hook} is not executable; chmod +x {hook}")
    read_fd, write_fd = os.pipe()
    try:
        process = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import os,sys; fd=int(sys.argv[1]); "
                "go=os.read(fd,1); os.close(fd); "
                "go == b'1' and os.execv(sys.argv[2], sys.argv[2:])",
                str(read_fd),
                str(hook),
            ],
            cwd=entry["path"],
            env={**os.environ, **hook_env(main, entry)},
            stdout=sys.stderr,
            stderr=sys.stderr,
            start_new_session=True,
            pass_fds=(read_fd,),
        )
    except OSError as error:
        os.close(write_fd)
        raise HdError(f"cannot start {hook}: {error}") from error
    finally:
        os.close(read_fd)
    group_clean = True
    try:
        entry["hook_pgid"] = process.pid
        entry["hook_identity"] = _hook_identity(process.pid)
        if entry["hook_identity"] is None:
            raise HdError("cannot safely identify hook process group; hook not started")
        save_entry(common, entry)
        os.write(write_fd, b"1")
        os.close(write_fd)
        write_fd = -1
        try:
            code = process.wait(timeout=HOOK_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            group_clean = False
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            _wait_group(process.pid)
            group_clean = True
            raise HdError(f"{hook} timed out after {HOOK_TIMEOUT_S}s") from None
        if code:
            raise HdError(f"{hook} failed (exit {code})")
    except BaseException:
        if process.poll() is None:
            group_clean = False
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            _wait_group(process.pid)
            group_clean = True
        raise
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        if group_clean:
            entry.pop("hook_pgid", None)
            entry.pop("hook_identity", None)
            save_entry(common, entry)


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


def cmd_create(
    name: str, *, base: str | None, branch: str | None, path: str | None, no_setup: bool = False
) -> str:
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
        entry["git_dir"] = gd
        save_entry(common, entry)
        try:
            if not no_setup:
                run_hook(main, common, entry, "setup")
        except HdError as error:
            entry["status"] = "setup_failed"
            save_entry(common, entry)
            raise HdError(f"{error}; run hd wt setup {name} or hd wt rm {name} --force") from error
        entry["status"] = "ready"
        save_entry(common, entry)
        return target
    finally:
        lock.release()


def cmd_setup(name: str) -> str:
    main, common = main_root_and_common_dir()
    lock = entry_lock(common, name)
    lock.acquire()
    try:
        entry = load_entry(common, name)
        if entry is None:
            raise HdError(f"unknown worktree {name}")
        if entry["status"] not in ("ready", "setup_failed", "creating"):
            raise HdError(f"worktree {name} cannot be set up while removing")
        rows = worktrees(main)
        match = _active(rows).get(entry["id"])
        if not match:
            raise _identity_error(entry, rows)
        if entry["path"] != match[0]:
            entry["previous_paths"] = list(
                dict.fromkeys([*entry.get("previous_paths", []), entry["path"]])
            )
        entry["path"], entry["git_dir"] = match
        recover_hook(common, entry, terminate=True)
        entry["status"] = "creating"
        entry.pop("teardown_done", None)
        save_entry(common, entry)
        try:
            run_hook(main, common, entry, "setup")
        except HdError:
            entry["status"] = "setup_failed"
            save_entry(common, entry)
            raise
        entry["status"] = "ready"
        save_entry(common, entry)
        return ""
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
            raise _identity_error(entry, rows)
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
        recover_hook(common, entry, terminate=force)
        if match:
            previous_status = entry["status"]
            entry["status"] = "removing"
            save_entry(common, entry)
            if entry.get("teardown_done") is not True:
                try:
                    run_hook(main, common, entry, "teardown")
                except HdError as error:
                    if "hook_pgid" in entry:
                        raise
                    if not force:
                        entry["status"] = previous_status
                        save_entry(common, entry)
                        raise
                    print(
                        f"WARNING: teardown failed: {error}; external resources for slot "
                        f"{entry['slot']} may remain",
                        file=sys.stderr,
                    )
                else:
                    entry["teardown_done"] = True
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


def _identity_error(entry: dict[str, Any], rows: list[dict[str, str]]) -> HdError:
    path = entry["path"]
    if (
        entry["status"] == "creating"
        and entry.get("git_dir") is None
        and any(os.path.realpath(row["worktree"]) == path for row in rows)
        and not _identity(_git_dir(path))
    ):
        return HdError(
            f"worktree {entry['name']} identity mismatch: inspect canonical checkout {path}; "
            "only if verified as the intended checkout, remove it with git worktree remove "
            f"(without force), then run hd wt rm {entry['name']} --force"
        )
    return HdError(f"worktree {entry['name']} identity mismatch")


def _enclosing_worktrees(cwd: str | Path) -> list[tuple[Path, dict[str, Any], Path]]:
    directory = Path(os.path.realpath(cwd))
    if not directory.is_dir():
        return []
    found: list[tuple[Path, dict[str, Any], Path]] = []
    seen: set[tuple[Path, str]] = set()
    while True:
        top = git_toplevel(directory)
        if top is None:
            break
        root = Path(os.path.realpath(top))
        result = git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
        if result.returncode:
            break
        common = Path(os.path.realpath(result.stdout.strip()))
        token = _identity(_git_dir(root))
        entries = _entries(common)
        matches = [entry for entry in entries if token and token == entry["id"]]
        if not matches:
            matches = [entry for entry in entries if str(root) == entry["path"]]
        for entry in matches:
            key = (common, entry["name"])
            if key not in seen:
                found.append((common, entry, root))
                seen.add(key)
        if root == root.parent:
            break
        directory = root.parent
    return found


def resolve_worktree(cwd: str | Path) -> tuple[Path, dict[str, Any]] | None:
    found = _enclosing_worktrees(cwd)
    return (found[0][0], found[0][1]) if found else None


@contextmanager
def named_admission(name: str) -> Iterator[str]:
    main, common = main_root_and_common_dir()
    lock = entry_lock(common, name)
    lock.acquire()
    try:
        entry = load_entry(common, name)
        if entry is None:
            raise HdError(f"unknown worktree {name}")
        match = _active(worktrees(main)).get(entry["id"])
        if entry["status"] != "ready" or not match:
            raise HdError(f"worktree {name} is not ready or identity changed")
        with _admission(match[0], skip=(common, name)):
            yield match[0]
    finally:
        lock.release()


@contextmanager
def _admission(cwd: str | Path, skip: tuple[Path, str] | None = None) -> Iterator[None]:
    found = _enclosing_worktrees(cwd)
    with ExitStack() as stack:
        for common, before, root in found:
            if (common, before["name"]) == skip:
                continue
            lock = entry_lock(common, before["name"])
            lock.acquire()
            stack.callback(lock.release)
            entry = load_entry(common, before["name"])
            if (
                not entry
                or entry["id"] != before["id"]
                or entry["status"] != "ready"
                or _identity(_git_dir(root)) != entry["id"]
            ):
                raise HdError(f"worktree {before['name']} is not ready or identity changed")
        yield


@contextmanager
def admission(cwd: str | Path) -> Iterator[None]:
    with _admission(cwd):
        yield
