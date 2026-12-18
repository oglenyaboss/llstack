from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .errors import HdError

GIT = "git"


def _git_env(index_file: Path | None) -> dict[str, str]:
    environment = dict(os.environ)
    if index_file is not None:
        environment["GIT_INDEX_FILE"] = str(index_file)
    return environment


def _git(
    index_file: Path | None, directory: str | Path, *args: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [GIT, "-C", str(directory), *args],
        capture_output=True,
        text=True,
        env=_git_env(index_file),
    )


def git_toplevel(directory: str | Path) -> Path | None:
    completed = _git(None, directory, "rev-parse", "--show-toplevel")
    top = completed.stdout.strip()
    if completed.returncode != 0 or not top:
        return None
    return Path(top)


def tree_root(directory: str | Path) -> Path:
    top = git_toplevel(directory)
    return Path(directory) if top is None else top


def git_common_root(directory: str | Path) -> Path | None:
    completed = _git(None, directory, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    if not raw:
        return git_toplevel(directory)
    common = Path(raw)
    if common.name == ".git":
        return common.parent
    return git_toplevel(directory)


def git_branch(directory: str | Path) -> str:
    completed = _git(None, directory, "symbolic-ref", "--short", "HEAD")
    if completed.returncode != 0:
        return ""
    return completed.stdout.strip()


def _index_path(directory: str | Path) -> Path | None:
    completed = _git(None, directory, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if completed.returncode != 0:
        return None
    raw = completed.stdout.strip()
    return Path(raw) if raw else None


def snapshot_tree(directory: str | Path) -> str:
    if _git(None, directory, "rev-parse", "--git-dir").returncode != 0:
        return ""
    with tempfile.TemporaryDirectory(prefix="hd-snapshot-") as temporary:
        index_file = Path(temporary) / "index"
        real_index = _index_path(directory)
        if real_index is not None and real_index.is_file():
            shutil.copy2(real_index, index_file)
        added = _git(index_file, directory, "add", "-A")
        if added.returncode != 0:
            raise HdError(f"git add -A failed in {directory}: {added.stderr.strip()}")
        written = _git(index_file, directory, "write-tree")
        if written.returncode != 0:
            raise HdError(f"git write-tree failed in {directory}: {written.stderr.strip()}")
        return written.stdout.strip()


def json_field(completed: subprocess.CompletedProcess[str], *keys: str) -> Any:
    if completed.returncode != 0:
        return None
    try:
        value: Any = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    for key in keys:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value
