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
    ("<one observable behavior>", "Lowercases ASCII input."),
    ('<what is removed or replaced, or "nothing">', "nothing"),
    (
        "<where a plausible implementation goes wrong, with the correct shape>"
        " (or `none — <reason>`)",
        "none — pure string helper",
    ),
    ("<public function, endpoint, component, or CLI command>", "slugify(input)"),
    ("<concrete input> → <exact expected literal>", '"Hello" → "hello"'),
    ("<edge input> → <exact expected result>", 'R2: "" → ""'),
    ("`path/to/file` `tests/file.test.ts`", "`src/a.txt`"),
    ("<one shell command proving Done when>", "test -f src/a.txt"),
)
HOOK = """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

fake = Path(os.environ["FAKE_DIR"])
target, session = sys.argv[1], sys.argv[2]
prompt = (fake / "agents" / target / "last-prompt").read_text(encoding="utf-8")
values = [
    line[len("OUTPUT_FILE: "):]
    for line in prompt.splitlines()
    if line.startswith("OUTPUT_FILE: ")
]
if values:
    path = Path(values[-1])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("payload\\n", encoding="utf-8")
record = {
    "type": "message",
    "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": "did it\\nSTATUS: done"}],
        "usage": {"input": 1000, "cacheRead": 2000, "cacheWrite": 0},
        "stopReason": "stop",
    },
}
with Path(session).open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(record) + "\\n")
"""


def filled_template() -> str:
    text = TEMPLATE.read_text(encoding="utf-8")
    for placeholder, value in FILLERS:
        text = text.replace(placeholder, value)
    return text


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
            "FAKE_SHELL_PID": str(os.getpid()),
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
    hook = root / "fake" / "on-prompt"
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


def test_install_md_zcode_pi_only_wording() -> None:
    install = (ROOT / "INSTALL.md").read_text(encoding="utf-8")
    assert "ZCode (standard roles" in install
    assert "experimental UI roles are pi-only" in install
