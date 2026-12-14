from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path

import hdlib.reply as reply
import pytest
from hdlib.errors import HdError

SKILL = Path(__file__).resolve().parents[1]
BANNER = (
    "herdr-delegate: you are the lead; these agents are still running (name role status ctx model):"
)
SHELLS = ("sh", "bash")
SCRUBBED = (
    "HC_TERMINAL_ID",
    "HERDR_ENV",
    "HD_SESSION",
    "HERDR_PANE_ID",
    "HD_CONFIG",
    "HD_HARNESS",
    "HD_MODEL",
    "HD_THINKING",
    "HD_PI_EXTENSIONS",
)


def _run(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    merged = dict(os.environ)
    for name in SCRUBBED:
        merged.pop(name, None)
    if env is not None:
        merged.update(env)
    return subprocess.run(
        argv,
        cwd=cwd,
        env=merged,
        input=input_text,
        capture_output=True,
        text=True,
    )


def _write_script(path: Path, body: str) -> Path:
    path.write_text("#!/usr/bin/env sh\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return path


def _compact_tree(tmp_path: Path, roster_script: str) -> Path:
    root = tmp_path / "skill"
    root.mkdir()
    shutil.copy2(SKILL / "on-compact.sh", root / "on-compact.sh")
    shutil.copy2(SKILL / "SKILL.md", root / "SKILL.md")
    _write_script(root / "hd", roster_script)
    return root


def _copied_skill(tmp_path: Path) -> Path:
    copy = tmp_path / "copied"
    shutil.copytree(SKILL, copy, ignore=shutil.ignore_patterns("__pycache__"))
    return copy


COMPACT_TRIGGERS: tuple[dict[str, str], ...] = (
    {"HERDR_ENV": "1"},
    {"HC_TERMINAL_ID": "t2"},
    {"HD_SESSION": "s1"},
)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "env",
    [
        {},
        {"HERDR_ENV": "0"},
        {"HC_TERMINAL_ID": "", "HERDR_ENV": "", "HD_SESSION": ""},
    ],
)
def test_compact_hook_is_silent_outside_herdr(
    tmp_path: Path, shell: str, env: dict[str, str]
) -> None:
    marker = tmp_path / "called"
    root = _compact_tree(tmp_path, f"printf 'w1 worker idle p1\\n'\n: > '{marker}'\n")
    result = _run([shell, str(root / "on-compact.sh")], cwd=tmp_path, env=env)
    assert result.returncode == 0
    assert result.stdout == ""
    assert not marker.exists()


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("trigger", COMPACT_TRIGGERS, ids=["herdr1", "herdr2", "explicit"])
def test_compact_hook_prints_roster_then_skill(
    tmp_path: Path, shell: str, trigger: dict[str, str]
) -> None:
    roster = "w1 worker idle ctx= model=prov/m1"
    root = _compact_tree(tmp_path, f"printf '%s\\n' '{roster}'\n")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _write_script(decoy / "hd", "printf 'decoy\\n'\n")
    env = {**trigger, "PATH": f"{decoy}:{os.environ['PATH']}"}
    result = _run([shell, str(root / "on-compact.sh")], cwd=tmp_path, env=env)
    assert result.returncode == 0
    assert result.stderr == ""
    expected = f"{BANNER}\n{roster}\n\n" + (root / "SKILL.md").read_text(encoding="utf-8")
    assert result.stdout == expected


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("body", ["", "exit 1\n"])
@pytest.mark.parametrize("trigger", COMPACT_TRIGGERS, ids=["herdr1", "herdr2", "explicit"])
def test_compact_hook_is_silent_without_a_roster(
    tmp_path: Path, shell: str, body: str, trigger: dict[str, str]
) -> None:
    root = _compact_tree(tmp_path, body)
    result = _run([shell, str(root / "on-compact.sh")], cwd=tmp_path, env=trigger)
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize("name", ["hd"])
def test_entrypoints_are_executable_python_shims(name: str) -> None:
    path = SKILL / name
    assert path.read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/env python3"
    assert os.access(path, os.X_OK)


def test_hd_refuses_without_a_session(tmp_path: Path) -> None:
    merged = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HD_SESSION", "HC_TERMINAL_ID", "HERDR_PANE_ID", "HERDR_ENV")
    }
    merged["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    merged["HOME"] = str(tmp_path)
    result = subprocess.run(
        [str(SKILL / "hd"), "ls"], cwd=tmp_path, env=merged, capture_output=True, text=True
    )
    assert result.returncode == 1
    assert "HD_SESSION=<id>" in result.stderr
    assert "Traceback" not in result.stderr


def test_hd_session_origins_do_not_collide(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    base = {"XDG_CACHE_HOME": str(cache), "HOME": str(tmp_path)}
    for label, extra, expected in (
        ("s", {"HD_SESSION": "hc_t2"}, "s_hc_t2"),
        ("hc", {"HC_TERMINAL_ID": "t2"}, "hc_t2"),
        ("h1", {"HERDR_PANE_ID": "wD:p1"}, "h1_wD_p1"),
    ):
        result = _run([str(SKILL / "hd"), "ls"], cwd=tmp_path, env={**base, **extra})
        assert result.returncode == 0, (label, result.stderr)
        assert (cache / "herdr-delegate" / "sessions" / expected).is_dir(), label
    invalid = _run([str(SKILL / "hd"), "ls"], cwd=tmp_path, env={**base, "HD_SESSION": "a..b"})
    assert invalid.returncode == 1
    assert "invalid HD_SESSION" in invalid.stderr
    assert not (cache / "herdr-delegate" / "sessions" / "s_a..b").exists()


@pytest.mark.parametrize("mode", ["copy", "symlink"])
def test_a_copied_skill_uses_its_own_hdlib_and_roles(tmp_path: Path, mode: str) -> None:
    copy = _copied_skill(tmp_path)
    sentinel = "local hdlib sentinel"
    env_source = copy / "hdlib" / "env.py"
    env_source.write_text(
        env_source.read_text(encoding="utf-8").replace("no hd session configured", sentinel),
        encoding="utf-8",
    )
    entry = copy
    if mode == "symlink":
        entry = tmp_path / "linked"
        entry.symlink_to(copy)
    work = tmp_path / "work"
    work.mkdir()
    outside = _run([str(entry / "hd"), "ls"], cwd=work)
    assert outside.returncode == 1
    assert sentinel in outside.stderr
    assert "Traceback" not in outside.stderr

    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps(
            {
                "default": {"harness": "pi", "model": "prov/m1"},
                "slots": {"custom": {"role": "nosuchrole"}},
            }
        ),
        encoding="utf-8",
    )
    env = {
        "HD_SESSION": "copied-test",
        "HD_CONFIG": str(config_path),
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "HOME": str(tmp_path),
    }
    spawn = _run([str(entry / "hd"), "spawn", "w1", "custom"], cwd=work, env=env)
    assert spawn.returncode == 1
    assert f"no role file: {copy / 'roles' / 'nosuchrole.md'}" in spawn.stderr
    assert "Traceback" not in spawn.stderr


PI_MESSAGE = {
    "type": "message",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "done"}],
        "stopReason": "stop",
    },
}


def test_reply_ignores_valid_non_object_session_entries() -> None:
    entries = [
        json.dumps(PI_MESSAGE),
        "null",
        "[]",
        '"note"',
        "42",
        "true",
        "",
    ]
    assert reply.reply_text(entries) == "done"
    assert reply.provider_error(entries) == ""


def test_reply_rejects_malformed_session_entries() -> None:
    for entries in (['{"broken"'], [json.dumps(PI_MESSAGE), "{broken"]):
        with pytest.raises(HdError, match="invalid session entry"):
            reply.reply_text(entries)
        with pytest.raises(HdError, match="invalid session entry"):
            reply.provider_error(entries)
