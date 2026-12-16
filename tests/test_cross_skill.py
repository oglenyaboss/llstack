"""Cross-skill check kept out of ``skills/herdr-delegate/tests`` (issue #27 D1).

The only case here is ``run_case issue_ready_template_passes_worker_brief_gate``
from ``test_review_gate.sh``: the shipped ``issue-workflow`` template must pass
the worker brief gate when the legacy ``sed`` placeholders are filled in. It
lives in the repository-level ``tests/`` directory so the skill test tree stays
standalone (no ``../issue-workflow`` path inside the skill).
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "herdr-delegate"
PYFAKE = SKILL / "tests" / "pyfake"
TEMPLATE = ROOT / "skills" / "issue-workflow" / "templates" / "issue-ready.md"
REMOVED_PREFIXES = ("HD_", "HERDR_", "ZCODE_")
REMOVED_NAMES = (
    "FAKE_DIR",
    "FAKE_SHELL_PID",
    "HOME",
    "PI_CODING_AGENT_DIR",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
)
R1_REQUIREMENT = "Lowercases ASCII input."
R2_REQUIREMENT = "Leaves empty input empty."
R1_CASE = 'R1: "Hello" → "hello"'
R2_CASE = 'R2: "" → ""'
TRAP_CASE = '"A" → "a"'
FILLERS = (
    ("<one sentence, the observable result>", "Return normalized slug for input."),
    ("`<sha>`", "`deadbeef`"),
    ("<fact> → `path/to/file:line`", "Helper lives at `src/a.txt:1`"),
    ("`path/to/file:start-end` (or `none`)", "none"),
    ("`path/to/test` (or `none`)", "none"),
    (
        '<verbatim answer from the decision owner, or "Not required: <one line why>".'
        " ADR link when the decision constrains future behavior.>",
        "Not required: internal helper.",
    ),
    (
        "<technical choice where the code leaves a choice open, or omit if none>",
        "Lowercase ASCII only.",
    ),
    ("- R1: <one observable behavior>", f"- R1: {R1_REQUIREMENT}"),
    ("- R2: <one observable behavior>", f"- R2: {R2_REQUIREMENT}"),
    ('<what is removed or replaced, or "nothing">', "nothing"),
    (
        "<where a plausible implementation goes wrong, with the correct shape>"
        " (or `none — <reason>`)",
        "none — pure string helper",
    ),
    ("<public function, endpoint, component, or CLI command>", "slugify(input)"),
    ("- R1: <concrete input> → <exact expected literal>", f"- {R1_CASE}"),
    ("- R2: <concrete input> → <exact expected literal>", f"- {R2_CASE}"),
    ("<edge input> → <exact expected result>", TRAP_CASE),
    ("`path/to/file` `tests/file.test.ts`", "`src/a.txt`"),
    ("<one shell command proving Done when>", "test -f src/a.txt"),
)
HOOK = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE_DIR"])
raw = sys.stdin.read()
try:
    payload = json.loads(raw) if raw.strip() else {}
except ValueError:
    payload = {}
prompt = payload.get("prompt") or payload.get("message") or ""
values = [
    line[len("OUTPUT_FILE: "):]
    for line in prompt.splitlines()
    if line.startswith("OUTPUT_FILE: ")
]
if values:
    path = Path(values[-1])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("payload\\n", encoding="utf-8")
message = {
    "role": "assistant",
    "content": [{"type": "text", "text": "did it\\nSTATUS: done"}],
    "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
    "stopReason": "stop",
}
for event in (
    {"type": "message_start", "message": {"role": "assistant", "content": []}},
    {"type": "message_end", "message": message},
    {"type": "turn_end", "message": message, "toolResults": []},
    {"type": "agent_end", "messages": [message]},
    {"type": "agent_settled"},
):
    sys.stdout.write(json.dumps(event) + "\\n")
    sys.stdout.flush()
"""


def filled_template() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    for placeholder, value in FILLERS:
        text = text.replace(placeholder, value)
    return text


def run_validate(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    interpreter = str(Path(sys.executable).resolve().parent)
    environment = {
        "PATH": os.pathsep.join([interpreter, os.environ.get("PATH", os.defpath)]),
        "HOME": str(tmp_path),
    }
    return subprocess.run(
        [str(SKILL / "hd"), "validate", *args],
        cwd=tmp_path,
        env=environment,
        capture_output=True,
        text=True,
    )


def child_environment(root: Path) -> dict[str, str]:
    environment = {
        name: value
        for name, value in os.environ.items()
        if not name.startswith(REMOVED_PREFIXES) and name not in REMOVED_NAMES
    }
    interpreter = str(Path(sys.executable).resolve().parent)
    inherited = environment.get("PATH", os.defpath)
    environment["PATH"] = os.pathsep.join([str(PYFAKE), interpreter, inherited])
    environment.update(
        {
            "HOME": str(root / "home"),
            "XDG_CACHE_HOME": str(root / "cache"),
            "XDG_CONFIG_HOME": str(root / "config-home"),
            "PI_CODING_AGENT_DIR": str(root / "pi"),
            "HD_CONFIG": str(root / "hd-config.json"),
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "test:p0",
            "HERDR_WORKSPACE_ID": "w1",
            "FAKE_DIR": str(root / "fake"),
        }
    )
    return environment


def test_issue_ready_template_passes_worker_brief_gate(tmp_path: Path) -> None:
    """run_case issue_ready_template_passes_worker_brief_gate (test_review_gate.sh)."""
    root = tmp_path.resolve()
    for name in ("home", "fake", "cache", "pi", "work"):
        (root / name).mkdir()
    (root / "work" / "src").mkdir()
    environment = child_environment(root)
    config = root / "hd-config.json"
    config.write_text(
        json.dumps({"default": {"harness": "pi", "model": "prov/m1"}}), encoding="utf-8"
    )
    hook = root / "fake" / "on-rpc-prompt"
    hook.write_text(HOOK, encoding="utf-8")
    hook.chmod(0o755)
    repo = root / "work"
    (repo / "src" / "a.txt").write_text("base\n", encoding="utf-8")
    for argv in (
        ["git", "init", "-q"],
        ["git", "add", "src/a.txt"],
        [
            "git",
            "-c",
            "user.name=test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "init",
        ],
    ):
        completed = subprocess.run(argv, cwd=repo, env=environment, capture_output=True, text=True)
        assert completed.returncode == 0, completed.stderr

    brief = filled_template()
    assert brief != TEMPLATE.read_text(encoding="utf-8")
    assert "<one sentence, the observable result>" not in brief
    brief_path = root / "issue-brief.md"
    brief_path.write_text(brief, encoding="utf-8")
    try:
        spawned = subprocess.run(
            [str(SKILL / "hd"), "spawn", "w1", "worker"],
            cwd=repo,
            env=environment,
            capture_output=True,
            text=True,
        )
        assert spawned.returncode == 0, spawned.stdout + spawned.stderr
        result = subprocess.run(
            [str(SKILL / "hd"), "ask", "w1", f"@{brief_path}"],
            cwd=repo,
            env=environment,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "STATUS: done" in result.stdout
    finally:
        subprocess.run(
            [str(SKILL / "hd"), "stop", "w1"],
            cwd=repo,
            env=environment,
            capture_output=True,
            text=True,
        )


def test_validate_filled_brief_offline_without_executing_commands(tmp_path: Path) -> None:
    """R1: the real gate runs offline and executes nothing from the brief."""
    marker = tmp_path / "ran"
    brief = filled_template().replace(
        "Check: `test -f src/a.txt`",
        f"Check: `touch {marker}`\nRed: `touch {marker}`",
    )
    assert f"Red: `touch {marker}`" in brief
    brief_path = tmp_path / "brief.md"
    brief_path.write_text(brief, encoding="utf-8")
    completed = run_validate(tmp_path, str(brief_path))
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout == ""
    assert not marker.exists()


def test_validate_rejects_a_requirement_without_a_case(tmp_path: Path) -> None:
    """R2: an omitted or ungrouped R2 case fails like hd ask; the Trap stays ordinary."""
    filled = filled_template()
    assert f"- {R1_CASE}" in filled
    assert f"- {R2_CASE}" in filled
    assert f"- Trap: {TRAP_CASE}" in filled
    assert R2_REQUIREMENT in filled
    variants = (
        filled.replace(f"- {R2_CASE}\n", ""),
        filled.replace(f"- {R2_CASE}", '- "" → ""'),
    )
    brief_path = tmp_path / "brief.md"
    for brief in variants:
        brief_path.write_text(brief, encoding="utf-8")
        completed = run_validate(tmp_path, str(brief_path))
        assert completed.returncode == 1
        assert "for: R2" in completed.stderr
        assert "Traceback" not in completed.stderr


def test_validate_without_a_path_prints_usage(tmp_path: Path) -> None:
    """R3: no path is a usage error that names the command."""
    completed = run_validate(tmp_path)
    assert completed.returncode == 2
    assert "hd validate" in completed.stdout
    assert completed.stderr == ""


def test_validate_reports_unreadable_briefs_without_a_traceback(tmp_path: Path) -> None:
    """Trap: a missing file or invalid UTF-8 is a diagnostic, not a traceback."""
    missing = run_validate(tmp_path, str(tmp_path / "absent.md"))
    assert missing.returncode == 1
    assert "absent.md" in missing.stderr
    assert "Traceback" not in missing.stderr
    invalid_path = tmp_path / "invalid.md"
    invalid_path.write_bytes(b"\xff\xfeGoal:\n")
    invalid = run_validate(tmp_path, str(invalid_path))
    assert invalid.returncode == 1
    assert "UTF-8" in invalid.stderr
    assert "Traceback" not in invalid.stderr


def test_brief_skill_docs_contract() -> None:
    """Sibling-skill half of the legacy brief_gate_r6_docs docs contract."""
    brief_doc = (ROOT / "skills" / "brief" / "SKILL.md").read_text(encoding="utf-8")
    assert "none — <reason>" in brief_doc


def test_install_md_scopes_check_to_worker_briefs() -> None:
    rows = [
        line
        for line in (ROOT / "INSTALL.md").read_text(encoding="utf-8").splitlines()
        if line.startswith("| `herdr-delegate` skill |")
    ]
    assert len(rows) == 1
    assert "worker brief's Check" in rows[0]


def test_install_md_pi_only_wording() -> None:
    install = (ROOT / "INSTALL.md").read_text(encoding="utf-8")
    assert "The worker executor is pi for every role" in install
    assert "`designer` and `ui-critic` are pi-only" in install
    assert "the experimental UI roles" not in install
    assert "executors/zcode.md" not in install
    assert "`hd resume <name>` to bring pi agents back" in install
    assert "Retired Codex sessions cannot be resumed" in install
    assert "ZCode" not in install
    assert "spawn fresh pi agents" in install
