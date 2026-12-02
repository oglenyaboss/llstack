from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import hdlib.reply as reply
import pytest
from hdlib.errors import HdError

SKILL = Path(__file__).resolve().parents[1]
BANNER = "herdr-delegate: you are the lead; these agents are still running (name role status pane):"
SHELLS = ("sh", "bash")
SCRUBBED = (
    "HERDR_ENV",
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


def _herdr_stub(directory: Path, shell_pid: int) -> Path:
    bindir = directory / "bin"
    bindir.mkdir(exist_ok=True)
    script = bindir / "herdr"
    script.write_text(
        "#!/usr/bin/env sh\n"
        'if [ "$1 $2" = "pane process-info" ]; then\n'
        f'  printf \'%s\\n\' \'{{"result":{{"process_info":{{"shell_pid":{shell_pid}}}}}}}\'\n'
        "  exit 0\n"
        "fi\n"
        "exit 1\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return bindir


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("herdr_env", [None, "0"])
def test_compact_hook_is_silent_outside_herdr(
    tmp_path: Path, shell: str, herdr_env: str | None
) -> None:
    marker = tmp_path / "called"
    root = _compact_tree(tmp_path, f"printf 'w1 worker idle p1\\n'\n: > '{marker}'\n")
    env = {} if herdr_env is None else {"HERDR_ENV": herdr_env}
    result = _run([shell, str(root / "on-compact.sh")], cwd=tmp_path, env=env)
    assert result.returncode == 0
    assert result.stdout == ""
    assert not marker.exists()


@pytest.mark.parametrize("shell", SHELLS)
def test_compact_hook_prints_roster_then_skill(tmp_path: Path, shell: str) -> None:
    roster = "w1 worker idle p1 ctx= model=prov/m1"
    root = _compact_tree(tmp_path, f"printf '%s\\n' '{roster}'\n")
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    _write_script(decoy / "hd", "printf 'decoy\\n'\n")
    env = {"HERDR_ENV": "1", "PATH": f"{decoy}:{os.environ['PATH']}"}
    result = _run([shell, str(root / "on-compact.sh")], cwd=tmp_path, env=env)
    assert result.returncode == 0
    assert result.stderr == ""
    expected = f"{BANNER}\n{roster}\n\n" + (root / "SKILL.md").read_text(encoding="utf-8")
    assert result.stdout == expected


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("body", ["", "exit 1\n"])
def test_compact_hook_is_silent_without_a_roster(tmp_path: Path, shell: str, body: str) -> None:
    root = _compact_tree(tmp_path, body)
    result = _run([shell, str(root / "on-compact.sh")], cwd=tmp_path, env={"HERDR_ENV": "1"})
    assert result.returncode == 0
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize("name", ["hd", "zcode-hook", "zcode-launch"])
def test_entrypoints_are_executable_python_shims(name: str) -> None:
    path = SKILL / name
    assert path.read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/env python3"
    assert os.access(path, os.X_OK)


def test_hd_refuses_outside_herdr(tmp_path: Path) -> None:
    result = _run([str(SKILL / "hd"), "ls"], cwd=tmp_path)
    assert result.returncode == 1
    assert "not inside Herdr" in result.stderr
    assert "Traceback" not in result.stderr


def test_hd_refuses_a_foreign_pane(tmp_path: Path) -> None:
    bindir = _herdr_stub(tmp_path, 1)
    env = {
        "HERDR_ENV": "1",
        "HERDR_PANE_ID": "test:p0",
        "PATH": f"{bindir}:{os.environ['PATH']}",
    }
    result = _run([str(SKILL / "hd"), "ls"], cwd=tmp_path, env=env)
    assert result.returncode == 1
    assert "not this process's pane" in result.stderr
    assert "Traceback" not in result.stderr


@pytest.mark.parametrize("mode", ["copy", "symlink"])
def test_a_copied_skill_uses_its_own_hdlib_and_roles(tmp_path: Path, mode: str) -> None:
    copy = _copied_skill(tmp_path)
    sentinel = "local hdlib sentinel"
    env_source = copy / "hdlib" / "env.py"
    env_source.write_text(
        env_source.read_text(encoding="utf-8").replace("not inside Herdr (HERDR_ENV!=1)", sentinel),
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
    bindir = _herdr_stub(tmp_path, os.getpid())
    env = {
        "HERDR_ENV": "1",
        "HERDR_PANE_ID": "test:p0",
        "HD_CONFIG": str(config_path),
        "PATH": f"{bindir}:{os.environ['PATH']}",
    }
    spawn = _run([str(entry / "hd"), "spawn", "w1", "custom"], cwd=work, env=env)
    assert spawn.returncode == 1
    assert f"no role file: {copy / 'roles' / 'nosuchrole.md'}" in spawn.stderr
    assert "Traceback" not in spawn.stderr

    launch = _run([str(entry / "zcode-launch")], cwd=work)
    assert launch.returncode == 1
    assert "zcode-launch: missing state directory" in launch.stderr
    assert "Traceback" not in launch.stderr


def test_zcode_hook_runs_from_a_copied_skill(tmp_path: Path) -> None:
    copy = _copied_skill(tmp_path)
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / "context.md").write_text("PRIVATE CONTEXT\n", encoding="utf-8")
    result = _run(
        [str(copy / "zcode-hook"), str(state_dir)],
        cwd=tmp_path,
        input_text=json.dumps({"hookEventName": "SessionStart", "sessionId": "s1"}),
    )
    assert result.returncode == 0
    payload: Any = json.loads(result.stdout)
    assert "PRIVATE CONTEXT" in payload["hookSpecificOutput"]["additionalContext"]
    assert "s1" in (state_dir / "events.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("zcode-hook", "zcode-hook: invalid hook input"),
        ("zcode-launch", "zcode-launch: missing state directory"),
    ],
)
def test_zcode_entrypoints_return_failure_status(tmp_path: Path, name: str, message: str) -> None:
    result = _run([str(SKILL / name)], cwd=tmp_path)
    assert result.returncode == 1
    assert message in result.stderr
    assert "Traceback" not in result.stderr


PI_MESSAGE = {
    "type": "message",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "done"}],
        "stopReason": "stop",
    },
}

CODEX_MESSAGE = {
    "type": "event_msg",
    "payload": {"type": "task_complete", "last_agent_message": "done"},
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
    assert reply.reply_text(entries, "pi") == "done"
    assert reply.provider_error(entries, "pi") == ""
    codex = [json.dumps(CODEX_MESSAGE), "null", "[]", '"note"', "42", "true"]
    assert reply.reply_text(codex, "codex") == "done"
    assert reply.provider_error(codex, "codex") == ""


def test_reply_rejects_malformed_session_entries() -> None:
    for entries in (['{"broken"'], [json.dumps(PI_MESSAGE), "{broken"]):
        with pytest.raises(HdError, match="invalid session entry"):
            reply.reply_text(entries, "pi")
        with pytest.raises(HdError, match="invalid session entry"):
            reply.provider_error(entries, "pi")
    with pytest.raises(HdError, match="invalid session entry"):
        reply.reply_text(["not json"], "codex")
