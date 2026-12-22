from __future__ import annotations

import contextlib
import fnmatch
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

from . import config, gitops
from .errors import HdError

CHECK_TIMEOUT_S = 600.0
KILL_GRACE_S = 0.5
TEST_DIRS = ("test", "tests", "__tests__", "spec", "testdata", "e2e")
TEST_PATTERNS = (
    "*_test.*",
    "*.test.*",
    "*.spec.*",
    "*-spec.*",
    "test_*",
    "*Test.*",
    "*Tests.*",
)
TOKEN = re.compile(r"`([^`]*)`")
LOCATION = re.compile(r"^(.+):([0-9]+)((-|–)([0-9]+))?$")
QUOTED_SEPARATOR = re.compile(r"[ \t]*(?:—|–|-|·)[ \t]*")
BACKTICK_RUN = re.compile(r"`+")
INTERNAL_ELLIPSIS = re.compile(r"(?:\.\.\.|…)+")
MISSING = re.compile(r"ABSENT:[ \t]+`([^`]+)`")
LINEREF = re.compile(r"^:?[0-9]+((-|–)[0-9]+)?$")
ELLIPSIS = re.compile(r"(\.\.\.|…)[ \t\n\r\f\v]*$")
LEADING_ELLIPSIS = re.compile(r"^[ \t\n\r\f\v]*(\.\.\.|…)+")
WHITESPACE = re.compile(r"[ \t\n\r\f\v]+")


@dataclass(frozen=True)
class Claims:
    cited: int
    bad: int
    absent: int
    found: int
    details: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, int]:
        return {
            "cited": self.cited,
            "bad": self.bad,
            "absent": self.absent,
            "found": self.found,
        }

    def header(self) -> str:
        return f"{self.cited} {self.bad} {self.absent} {self.found}"


def _environment(env: Mapping[str, str] | None) -> dict[str, str]:
    base = dict(os.environ if env is None else env)
    base.pop("HD_IN_FINISH", None)
    return base


def _kill_group(process: subprocess.Popen[str]) -> None:
    try:
        pgid = os.getpgid(process.pid)
    except ProcessLookupError:
        pgid = None
    if pgid is not None:
        try:
            os.killpg(pgid, signal.SIGTERM)
        except ProcessLookupError:
            pgid = None
    if process.poll() is None:
        try:
            process.wait(timeout=KILL_GRACE_S)
        except subprocess.TimeoutExpired:
            if pgid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pgid, signal.SIGKILL)
            process.wait()
    if pgid is not None:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pgid, signal.SIGKILL)


class _CheckInterrupted(Exception):
    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


SIGNAL_EXIT: dict[int, int] = {signal.SIGTERM: 143, signal.SIGINT: 130, signal.SIGHUP: 129}
_cancellation = threading.local()


def begin_cancellation() -> None:
    _cancellation.active = True
    _cancellation.code = 0


def end_cancellation() -> None:
    _cancellation.active = False
    _cancellation.code = 0


def note_cancellation(signum: int) -> None:
    if getattr(_cancellation, "active", False) and not getattr(_cancellation, "code", 0):
        _cancellation.code = SIGNAL_EXIT.get(signum, 143)


def cancellation_active() -> bool:
    return bool(getattr(_cancellation, "active", False))


def cancellation_code() -> int:
    return int(getattr(_cancellation, "code", 0))


_LAST_CHECK_TIMED_OUT = threading.local()


def last_check_timed_out() -> bool:
    return getattr(_LAST_CHECK_TIMED_OUT, "value", None) is True


def raise_if_cancelled() -> None:
    code = cancellation_code()
    if code:
        raise SystemExit(code)


def _interrupt(signum: int, frame: FrameType | None) -> None:
    raise _CheckInterrupted(signum)


def _install_signal_handlers() -> dict[int, Any]:
    if threading.current_thread() is not threading.main_thread():
        return {}
    previous: dict[int, Any] = {}
    for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        try:
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, _interrupt)
        except (ValueError, OSError):
            previous.pop(signum, None)
    return previous


def _restore_signal_handlers(previous: dict[int, Any]) -> None:
    for signum, handler in previous.items():
        try:
            signal.signal(signum, signal.SIG_DFL if handler is None else handler)
        except (ValueError, OSError):
            continue


def _write(path: str | Path, content: str) -> None:
    Path(path).write_text(content, encoding="utf-8")


def run_check(
    check: str,
    *,
    cwd: str | Path,
    timeout_s: float = CHECK_TIMEOUT_S,
    run_dir: str | Path | None = None,
    name: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    _LAST_CHECK_TIMED_OUT.value = False
    if run_dir is not None and name is not None:
        (Path(run_dir) / f"{name}.check-exit").unlink(missing_ok=True)
    raise_if_cancelled()
    if not check:
        return 0, ""
    process = subprocess.Popen(
        ["bash", "-o", "pipefail", "-c", check],
        cwd=str(cwd),
        env=_environment(env),
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    rc = 0
    previous = _install_signal_handlers()
    try:
        try:
            raise_if_cancelled()
            output, _ = process.communicate(timeout=timeout_s)
            rc = process.returncode
            if rc < 0:
                rc = 128 - rc
            raise_if_cancelled()
        except subprocess.TimeoutExpired:
            _LAST_CHECK_TIMED_OUT.value = True
            _restore_signal_handlers(previous)
            previous = {}
            _kill_group(process)
            output, _ = process.communicate()
            rc = 124
        except _CheckInterrupted as interrupted:
            _restore_signal_handlers(previous)
            previous = {}
            _kill_group(process)
            output, _ = process.communicate()
            rc = 124
            if cancellation_active():
                raise SystemExit(SIGNAL_EXIT.get(interrupted.signum, 143)) from None
        except BaseException:
            _restore_signal_handlers(previous)
            previous = {}
            _kill_group(process)
            process.communicate()
            raise
    finally:
        _restore_signal_handlers(previous)
    raise_if_cancelled()
    if run_dir is not None and name is not None:
        directory = Path(run_dir)
        _write(directory / f"{name}.check-exit", f"{rc}\n")
        _write(directory / f"{name}.check-out", output.rstrip("\n") + "\n")
    raise_if_cancelled()
    return rc, output


_SCOPE_SCRIPT = r"""
while IFS= read -r -d '' path; do
    for pattern; do
        if [[ "$path" == "$pattern" || "$path" == $pattern ]] ||
            [[ "$pattern" == */ && "$path" == "$pattern"* ]]; then
            continue 2
        fi
    done
    printf '%s\0' "$path" || exit
done
"""


def scope_pattern_matches(path: str, pattern: str) -> bool:
    return not scope_matches([path], [pattern])


def scope_matches(changed: Sequence[str], scope: Sequence[str]) -> list[str]:
    if not changed or not scope:
        return list(changed)
    env = dict(os.environ)
    env.pop("BASH_ENV", None)
    try:
        completed = subprocess.run(
            ["bash", "-c", _SCOPE_SCRIPT, "scope", *scope],
            input=b"".join(os.fsencode(path) + b"\0" for path in changed),
            capture_output=True,
            env=env,
        )
    except OSError as error:
        raise HdError(f"could not run Bash Scope matcher: {error}") from error
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        raise HdError(f"Bash Scope matcher exited {completed.returncode}: {stderr}")
    return [os.fsdecode(path) for path in completed.stdout.split(b"\0")[:-1]]


def _read(run_dir: str | Path, name: str, suffix: str) -> str:
    try:
        content = (Path(run_dir) / f"{name}.{suffix}").read_bytes()
        return content.decode("utf-8", errors="surrogateescape").rstrip("\n")
    except OSError:
        return ""


def _decode_line_list(data: bytes) -> list[str]:
    if data.startswith(b"\x00"):
        body = data[1:]
        if not body:
            return []
        parts = body.split(b"\x00")
        if parts and parts[-1] == b"":
            parts.pop()
        return [part.decode("utf-8", "surrogateescape") for part in parts]
    text = data.decode("utf-8", "surrogateescape")
    if not text:
        return []
    core = text[:-1] if text.endswith("\n") else text
    if not core:
        return []
    return core.split("\n")


def _encode_line_list(values: Sequence[str]) -> bytes:
    items = list(values)
    if any("\n" in value for value in items):
        return b"\x00" + b"".join(
            value.encode("utf-8", "surrogateescape") + b"\x00" for value in items
        )
    return "".join(f"{value}\n" for value in items).encode("utf-8", "surrogateescape")


def _write_lines(path: Path, values: Sequence[str]) -> None:
    path.write_bytes(_encode_line_list(values))


def _diff_changed(cwd: str | Path, base: str) -> list[str]:
    root = gitops.tree_root(cwd)
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "diff.relative=false",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            base,
            gitops.snapshot_tree(cwd),
        ],
        capture_output=True,
    )
    if completed.returncode != 0:
        return []
    return [
        part.decode("utf-8", "surrogateescape") for part in completed.stdout.split(b"\x00") if part
    ]


def diff_changed_strict(cwd: str | Path, base: str) -> list[str]:
    if not base:
        raise HdError(f"git diff failed in {cwd}: missing base snapshot")
    try:
        current = gitops.snapshot_tree(cwd)
    except HdError as error:
        raise HdError(f"git snapshot failed in {cwd}: {error}") from error
    if not current:
        raise HdError(f"git snapshot failed in {cwd}: not a git tree")
    root = gitops.tree_root(cwd)
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "diff.relative=false",
            "-c",
            "core.quotePath=false",
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            base,
            current,
        ],
        capture_output=True,
    )
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise HdError(f"git diff failed in {cwd}: {detail or 'exit ' + str(completed.returncode)}")
    return [
        part.decode("utf-8", "surrogateescape") for part in completed.stdout.split(b"\x00") if part
    ]


def _git_text_strict(repo: Path, *args: str) -> str:
    completed = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if completed.returncode != 0 or not completed.stdout.strip():
        detail = completed.stderr.strip()
        raise HdError(
            f"git {' '.join(args)} failed in {repo}: "
            f"{detail or 'exit ' + str(completed.returncode)}"
        )
    return completed.stdout.strip()


def git_state_fingerprint_strict(cwd: str | Path) -> str:
    root = gitops.tree_root(cwd)
    root_write_tree = _git_text_strict(root, "write-tree")
    entries: list[dict[str, str]] = []
    visited: set[str] = set()

    def visit(repo: Path, prefix: bytes) -> None:
        real = os.path.realpath(repo)
        if real in visited:
            return
        visited.add(real)
        completed = subprocess.run(
            ["git", "-C", str(repo), "-c", "core.quotePath=false", "ls-files", "-s", "-z"],
            capture_output=True,
        )
        if completed.returncode != 0:
            detail = completed.stderr.decode("utf-8", "surrogateescape").strip()
            raise HdError(
                f"git ls-files failed in {repo}: {detail or 'exit ' + str(completed.returncode)}"
            )
        for record in completed.stdout.split(b"\x00"):
            if not record:
                continue
            meta, separator, raw_path = record.partition(b"\t")
            fields = meta.split()
            if not separator or len(fields) < 2:
                raise HdError(f"git ls-files returned a malformed entry in {repo}")
            if fields[0] != b"160000":
                continue
            rel_bytes = prefix + raw_path
            rel_hex = rel_bytes.hex()
            sub_dir = repo / os.fsdecode(raw_path)
            if not (sub_dir / ".git").exists():
                entries.append(
                    {
                        "path": rel_hex,
                        "state": "uninitialized",
                        "oid": fields[1].decode("ascii", errors="replace"),
                    }
                )
                continue
            head = _git_text_strict(sub_dir, "rev-parse", "HEAD")
            write_tree = _git_text_strict(sub_dir, "write-tree")
            snapshot = gitops.snapshot_tree(sub_dir)
            if not snapshot:
                raise HdError(f"git snapshot failed in {sub_dir}: not a git tree")
            entries.append(
                {
                    "path": rel_hex,
                    "state": "checked-out",
                    "head": head,
                    "write_tree": write_tree,
                    "snapshot_tree": snapshot,
                }
            )
            visit(sub_dir, rel_bytes + b"/")

    visit(root, b"")
    entries.sort(key=lambda entry: entry["path"])
    payload = {"root_write_tree": root_write_tree, "submodules": entries}
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def run_scope(
    changed: Sequence[str] | None = None,
    scope: Sequence[str] | None = None,
    *,
    cwd: str | Path | None = None,
    base: str | None = None,
    run_dir: str | Path | None = None,
    name: str | None = None,
    role: str = "",
) -> list[str]:
    directory = Path(run_dir) if run_dir is not None else None
    if directory is not None and name is not None:
        (directory / f"{name}.changed").unlink(missing_ok=True)
        (directory / f"{name}.outside").unlink(missing_ok=True)
    if changed is None:
        if directory is None or name is None:
            raise HdError("run_scope needs changed paths or a run_dir and name")
        base = _read(directory, name, "base") if base is None else base
        if not base:
            return []
        cwd = _read(directory, name, "cwd") or cwd or os.getcwd()
        changed = _diff_changed(cwd, base)
        _write_lines(directory / f"{name}.changed", changed)
    elif directory is not None and name is not None:
        _write_lines(directory / f"{name}.changed", changed)
    if scope is None:
        if directory is None or name is None:
            raise HdError("run_scope needs a scope or a run_dir and name")
        try:
            scope_data = (directory / f"{name}.scope").read_bytes()
        except OSError:
            scope_data = b""
        scope = [line for line in _decode_line_list(scope_data) if line]
    if directory is not None and name is not None and not scope:
        if role in config.TREE_READONLY_ROLES:
            if not changed:
                return []
        else:
            return []
    outside = scope_matches(changed, scope)
    if directory is not None and name is not None:
        _write_lines(directory / f"{name}.outside", outside)
    return outside


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        raise IsADirectoryError(str(path))


def _copy_preserving(source: Path, target: Path) -> None:
    if source.is_symlink():
        if target.is_symlink() or target.is_file():
            _remove(target)
        os.symlink(os.readlink(source), target)
    else:
        shutil.copy2(source, target)


def _restore_entry(root: Path, red: Path, kind: str, path: str) -> bool:
    backup = red / "files" / path
    destination = root / path
    if kind in ("modified", "added"):
        if not backup.is_file() and not backup.is_symlink():
            return False
        destination.parent.mkdir(parents=True, exist_ok=True)
        _remove(destination)
        _copy_preserving(backup, destination)
        if backup.is_symlink():
            return destination.is_symlink() and os.readlink(destination) == os.readlink(backup)
        return destination.is_file() and destination.read_bytes() == backup.read_bytes()
    if kind == "deleted":
        try:
            _remove(destination)
        except FileNotFoundError:
            return True
        return True
    return True


def restore_red(root: str | Path, red: str | Path) -> int:
    root_path = Path(root)
    red_path = Path(red)
    listing = red_path / "list"
    if not listing.is_file():
        return 0
    count = 0
    failed = False
    for line in _decode_line_list(listing.read_bytes()):
        if not line:
            continue
        if "\t" in line:
            kind, path = line.split("\t", 1)
        else:
            kind, path = line, line
        try:
            if _restore_entry(root_path, red_path, kind, path):
                count += 1
            elif kind in ("modified", "added"):
                failed = True
            else:
                count += 1
        except OSError:
            failed = True
    if failed:
        print(f"--- red: WARNING restore mismatch, backups in {red}", file=sys.stderr)
        raise HdError(f"red restore failed; backups in {red}")
    shutil.rmtree(red_path)
    return count


def red_candidates(changed: Sequence[str]) -> tuple[bool, list[str]]:
    tests = False
    files: list[str] = []
    for path in changed:
        parts = path.split("/")
        if "/" in path and any(part in TEST_DIRS for part in parts[:-1]):
            tests = True
            continue
        basename = parts[-1]
        if any(fnmatch.fnmatchcase(basename, pattern) for pattern in TEST_PATTERNS):
            tests = True
        elif basename.endswith(".md"):
            continue
        else:
            files.append(path)
    return tests, files


def _git_mode(root: Path, base: str, path: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), "ls-tree", base, "--", f":(literal){path}"],
        capture_output=True,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        return ""
    return completed.stdout.split(maxsplit=1)[0].decode("ascii")


def _git_blob(root: Path, spec: str) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(root), "cat-file", "blob", spec],
        capture_output=True,
    )
    if completed.returncode != 0:
        raise HdError(f"cannot read {spec} from {root}")
    return completed.stdout


def _stage_entry(root: Path, red: Path, base: str, path: str) -> tuple[str, str]:
    parent = posixpath.dirname(path)
    ancestor = parent
    while ancestor not in (".", ""):
        if (root / ancestor).is_symlink():
            raise HdError(f"cannot revert {path} through symlink {ancestor}")
        ancestor = posixpath.dirname(ancestor)
    target = root / path
    if target.is_dir() and not target.is_symlink():
        raise HdError(f"cannot revert directory {path} as a file")
    mode = _git_mode(root, base, path)
    if mode == "":
        kind = "added"
    elif mode in ("100644", "100755", "120000"):
        kind = "modified" if target.is_file() or target.is_symlink() else "deleted"
        backup = red / "base" / path
        backup.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            content = _git_blob(root, f"{base}:{path}")
            os.symlink(content.decode("utf-8", errors="surrogateescape"), backup)
        else:
            backup.write_bytes(_git_blob(root, f"{base}:{path}"))
            os.chmod(backup, int(mode[-3:], 8))
    else:
        raise HdError(f"cannot revert {path} with git mode {mode}")
    if kind != "deleted":
        backup = red / "files" / path
        backup.parent.mkdir(parents=True, exist_ok=True)
        _copy_preserving(target, backup)
    return kind, path


def _revert_entry(root: Path, red: Path, kind: str, path: str) -> None:
    destination = root / path
    with contextlib.suppress(FileNotFoundError):
        _remove(destination)
    if kind != "added":
        destination.parent.mkdir(parents=True, exist_ok=True)
        _copy_preserving(red / "base" / path, destination)


def run_red(
    check: str,
    *,
    cwd: str | Path,
    red: str | Path,
    base: str,
    changed: Sequence[str],
    check_exit: int | str | None,
    role: str = "worker",
    concurrent: bool = False,
    red_skip: bool = False,
    done: bool = False,
    must_pass_green: bool = False,
    timeout_s: float = CHECK_TIMEOUT_S,
    deadline: float | None = None,
    env: Mapping[str, str] | None = None,
    out_path: str | Path | None = None,
    exit_path: str | Path | None = None,
) -> int | None:
    red_path = Path(red)
    if out_path is not None:
        Path(out_path).unlink(missing_ok=True)
    if exit_path is not None:
        Path(exit_path).unlink(missing_ok=True)
    if role != "worker" or str(check_exit).strip() != "0" or concurrent or red_skip or not changed:
        return None
    if not done:
        return None
    tests, files = red_candidates(changed)
    if not tests or not files:
        return None
    if (red_path / "list").exists():
        raise HdError(f"interrupted red run at {red}")

    def _remaining_timeout() -> float:
        if deadline is None:
            return timeout_s
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("red run deadline exceeded")
        return remaining

    if must_pass_green:
        green_rc, green_out = run_check(check, cwd=cwd, timeout_s=_remaining_timeout(), env=env)
        if green_rc != 0:
            if out_path is not None:
                _write(out_path, green_out.rstrip("\n") + "\n")
            raise HdError(f"Red command `{check}` failed on implemented tree (exit={green_rc})")
    root = gitops.tree_root(cwd)
    shutil.rmtree(red_path, ignore_errors=True)
    red_path.mkdir(parents=True)
    entries: list[tuple[str, str]] = []
    rc = 0
    output = ""
    try:
        for path in files:
            entries.append(_stage_entry(root, red_path, base, path))
        listing = red_path / "pending"
        _write_lines(listing, [f"{kind}\t{path}" for kind, path in entries])
        listing.replace(red_path / "list")
        for kind, path in entries:
            _revert_entry(root, red_path, kind, path)
        rc, output = run_check(check, cwd=cwd, timeout_s=_remaining_timeout(), env=env)
        if out_path is not None:
            _write(out_path, output.rstrip("\n") + "\n")
        if exit_path is not None:
            _write(exit_path, f"{rc}\n")
    except BaseException:
        if (red_path / "list").exists():
            with contextlib.suppress(Exception):
                restore_red(root, red_path)
        else:
            shutil.rmtree(red_path, ignore_errors=True)
        raise
    try:
        restore_red(root, red_path)
    except HdError:
        if exit_path is not None:
            Path(exit_path).unlink(missing_ok=True)
        raise
    return rc


def normalize_quote(quote: str) -> str:
    return WHITESPACE.sub("", ELLIPSIS.sub("", quote, count=1))


def _window(text: str, start: int, end: int) -> str:
    lines = text.splitlines()
    low = max(start - 3, 1)
    high = end + 3
    return WHITESPACE.sub("", " ".join(lines[low - 1 : high]))


def _matches_window_pass(window: str, quote: str, *, min_plain_len: int = 1) -> bool:
    if not window:
        return False
    normalized = normalize_quote(quote)
    if len(normalized) >= min_plain_len and normalized in window:
        return True
    leading = LEADING_ELLIPSIS.match(quote)
    if leading:
        body = quote[leading.end() :]
        normalized = normalize_quote(body)
        if len(normalized) >= max(min_plain_len, 4) and normalized in window:
            return True
        trimmed = ELLIPSIS.sub("", body, count=1)
    else:
        trimmed = ELLIPSIS.sub("", quote, count=1)
    if not INTERNAL_ELLIPSIS.search(trimmed):
        if not normalized:
            return False
        stripped = normalized.rstrip(".,;:")
        return len(stripped) >= max(min_plain_len, 4) and stripped in window
    segments = [WHITESPACE.sub("", segment) for segment in INTERNAL_ELLIPSIS.split(trimmed)]
    segments = [segment for segment in segments if segment]
    if len(segments) < 2 or any(len(segment) < 3 for segment in segments):
        return False
    pos = 0
    matched_len = 0
    for index, segment in enumerate(segments):
        found = window.find(segment, pos)
        if found == -1 and index == len(segments) - 1:
            tail = segment.rstrip(".,;:")
            if len(tail) >= 4:
                found = window.find(tail, pos)
            if found == -1:
                return False
            matched_len += len(tail)
            pos = found + len(tail)
        elif found == -1:
            return False
        else:
            matched_len += len(segment)
            pos = found + len(segment)
    return matched_len >= 10


def _quote_matches_window(window: str, quote: str) -> bool:
    if _matches_window_pass(window, quote, min_plain_len=1):
        return True
    if "`" in window:
        return _matches_window_pass(
            window.replace("`", ""), quote.replace("`", ""), min_plain_len=4
        )
    return False


def _git_grep(string: str, cwd: str | Path) -> list[str]:
    completed = subprocess.run(
        ["git", "grep", "-n", "-I", "-F", "-z", "-e", string],
        cwd=str(cwd),
        capture_output=True,
    )
    if completed.returncode != 0:
        return []
    parts = completed.stdout.split(b"\0")
    matches: list[str] = []
    index = 0
    while index + 1 < len(parts) and len(matches) < 10:
        path = parts[index].decode("utf-8", errors="replace")
        number = parts[index + 1].decode("utf-8", errors="replace")
        if not path:
            break
        matches.append(f"{path}:{number}")
        if index + 2 < len(parts):
            rest = parts[index + 2]
            offset = rest.find(b"\n")
            parts[index + 2] = rest[offset + 1 :] if offset >= 0 else b""
        index += 2
    return matches


def _plain_grep(string: str, cwd: str | Path) -> list[str]:
    completed = subprocess.run(
        ["grep", "-rnIF", "-Z", "--exclude-dir=.git", "-e", string, "."],
        cwd=str(cwd),
        capture_output=True,
    )
    if completed.returncode not in (0, 1):
        return []
    parts = completed.stdout.split(b"\0")
    matches: list[str] = []
    index = 0
    while index < len(parts) and len(matches) < 10:
        path = parts[index].decode("utf-8", errors="replace")
        if not path:
            break
        rest = parts[index + 1] if index + 1 < len(parts) else b""
        line = rest.split(b":", 1)[0].decode("utf-8", errors="replace")
        matches.append(f"{path}:{line}")
        offset = rest.find(b"\n")
        if index + 1 < len(parts):
            parts[index + 1] = rest[offset + 1 :] if offset >= 0 else b""
        index += 1
    return matches


def claim_matches(
    string: str,
    *,
    cwd: str | Path,
    in_git: bool | None = None,
) -> list[str]:
    if in_git is None:
        completed = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
        )
        in_git = completed.returncode == 0 and completed.stdout.strip() == "true"
    if in_git:
        return _git_grep(string, cwd)
    return _plain_grep(string, cwd)


def _resolve_ref(cwd: str | Path, raw_path: str, quote: str, start: int, end: int) -> str:
    if ":" not in raw_path:
        return "no such file"
    reference, _, git_path = raw_path.partition(":")
    if git_path.startswith("./"):
        git_path = git_path[2:]
    spec = f"{reference}:{git_path}"
    kind = subprocess.run(
        ["git", "-C", str(cwd), "cat-file", "-t", spec],
        capture_output=True,
        text=True,
    )
    if kind.returncode != 0 or kind.stdout.strip() != "blob":
        return "no such file"
    blob = subprocess.run(
        ["git", "-C", str(cwd), "cat-file", "blob", spec],
        capture_output=True,
    )
    if blob.returncode != 0:
        return "no such file"
    text = blob.stdout.decode("utf-8", errors="replace")
    if _quote_matches_window(_window(text, start, end), quote):
        return ""
    return "not within 3 lines"


def _quote_matches_file(cwd: str | Path, path: str, quote: str, start: int, end: int) -> bool:
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return _quote_matches_window(_window(text, start, end), quote)


def _resolve_citation(
    cwd: str | Path,
    raw_path: str,
    quote: str,
    start: int,
    end: int,
    in_git: bool,
    home: str,
) -> str:
    path = raw_path
    if path.startswith("~/"):
        path = f"{home}/{path[2:]}"
    if not path.startswith("/"):
        path = f"{cwd}/{path}"
    if Path(path).is_file() and _quote_matches_file(cwd, path, quote, start, end):
        return ""
    if Path(path).is_file():
        return "not within 3 lines"
    if in_git:
        return _resolve_ref(cwd, raw_path, quote, start, end)
    return "no such file"


@dataclass
class _Accumulator:
    cited: int = 0
    bad: int = 0
    absent: int = 0
    found: int = 0
    bad_lines: list[str] = field(default_factory=list)
    found_lines: list[str] = field(default_factory=list)

    def claims(self) -> Claims:
        return Claims(
            cited=self.cited,
            bad=self.bad,
            absent=self.absent,
            found=self.found,
            details=tuple(self.bad_lines + self.found_lines),
        )


def _match_quoted(rest: str) -> tuple[str | None, int] | None:
    separator = QUOTED_SEPARATOR.match(rest)
    if separator is None:
        return None
    opening = BACKTICK_RUN.match(rest, separator.end())
    if opening is None:
        return None
    width = len(opening.group())
    for run in BACKTICK_RUN.finditer(rest, opening.end()):
        if len(run.group()) != width:
            continue
        quote = rest[opening.end() : run.start()]
        if (
            width >= 2
            and len(quote) >= 2
            and quote.startswith(" ")
            and quote.endswith(" ")
            and quote.strip(" ")
        ):
            quote = quote[1:-1]
        return quote, run.end()
    return None, opening.end()


def _scan_citations(line: str, cwd: str | Path, in_git: bool, home: str, acc: _Accumulator) -> None:
    rest = line
    while True:
        token = TOKEN.search(rest)
        if token is None:
            return
        rest = rest[token.end() :]
        location = LOCATION.fullmatch(token.group(1))
        if location is None:
            continue
        matched = _match_quoted(rest)
        if matched is None:
            continue
        cite = token.group(1)
        path = location.group(1)
        start = int(location.group(2))
        end = int(location.group(5) or location.group(2))
        quote, matched_end = matched
        rest = rest[matched_end:]
        if quote is None:
            acc.cited += 1
            acc.bad += 1
            acc.bad_lines.append(f"  {cite}: unterminated quote")
            continue
        if LINEREF.fullmatch(quote):
            continue
        acc.cited += 1
        reason = _resolve_citation(cwd, path, quote, start, end, in_git, home)
        if reason:
            acc.bad += 1
            acc.bad_lines.append(f"  {cite} `{quote}`: {reason}")


def _scan_absent(line: str, cwd: str | Path, in_git: bool, acc: _Accumulator) -> None:
    rest = line
    while True:
        missing = MISSING.search(rest)
        if missing is None:
            return
        rest = rest[missing.end() :]
        string = missing.group(1)
        acc.absent += 1
        matches = claim_matches(string, cwd=cwd, in_git=in_git)
        if not matches:
            continue
        acc.found += 1
        acc.found_lines.append(f"  ABSENT `{string}`: {', '.join(matches)}")


def run_claims(
    out_text: str,
    *,
    cwd: str | Path,
    claims_path: str | Path | None = None,
    in_git: bool | None = None,
    home: str | Path | None = None,
) -> Claims:
    if claims_path is not None:
        Path(claims_path).unlink(missing_ok=True)
    if in_git is None:
        completed = subprocess.run(
            ["git", "-C", str(cwd), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
        )
        in_git = completed.returncode == 0 and completed.stdout.strip() == "true"
    home_path = str(home) if home is not None else os.environ.get("HOME", "")
    accumulator = _Accumulator()
    for line in out_text.splitlines():
        _scan_citations(line, cwd, in_git, home_path, accumulator)
        _scan_absent(line, cwd, in_git, accumulator)
    claims = accumulator.claims()
    if claims_path is not None:
        body = "".join(f"{detail}\n" for detail in claims.details)
        _write(claims_path, f"{claims.header()}\n{body}")
    return claims
