"""Skill-local contracts ported from the hd Bash suite.

Everything here resolves inside this skill directory, so a copy of
``skills/herdr-delegate/`` alone can run this module:

* ``test_hygiene.sh``: hygiene_no_author_paths, hygiene_no_hardwired_model,
  hygiene_driver_is_executable (3 legacy cases)
* ``test_skill_paths.sh``: skill_dir_copied, skill_dir_through_symlink
  (2 legacy cases)
* the strict quoted-scalar frontmatter contract for this skill's own SKILL.md
* the ``on-compact.sh`` runtime contract under sh and bash

The cross-skill frontmatter case (``test_frontmatter.sh``) stays in the
repository's root ``tests/test_skill_frontmatter.py`` so this directory never
reaches into sibling skills.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
from conftest import HdEnv, copied_skill

SKILL = Path(__file__).resolve().parents[1]
BANNER = (
    "herdr-delegate: you are the lead; these agents are still running (name role status ctx model):"
)
AUTHOR_PATH = re.compile(r"/(?:home|Users)/[^/\s]+/")
FIXED_DRIVER_PATH = "~/.claude/skills"
HARDWIRED_MODEL = re.compile(r"opencode-go|deepseek|qwen|anthropic/|openai/")
DEFAULT_MODEL = re.compile(r'DEFAULT_MODEL="[^$]')
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
SHELLS = ("sh", "bash")


def skill_files() -> list[Path]:
    files: list[Path] = []
    for path in sorted(SKILL.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(SKILL)
        if {"tests", ".git", "__pycache__"} & set(relative.parts):
            continue
        if path.suffix in (".pyc", ".pyo"):
            continue
        files.append(path)
    return files


def grep(files: list[Path], pattern: re.Pattern[str]) -> list[str]:
    hits: list[str] = []
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(SKILL)}:{number}: {line}")
    return hits


def python_sources() -> list[Path]:
    return [SKILL / "hd", *sorted((SKILL / "hdlib").rglob("*.py"))]


def markdown_sources() -> list[Path]:
    return [path for path in skill_files() if path.suffix == ".md"]


def test_hygiene_no_author_paths() -> None:
    """run_case hygiene_no_author_paths (test_hygiene.sh)."""
    author_paths = grep(skill_files(), AUTHOR_PATH)
    assert not author_paths, f"author path or repo URL in the skill: {author_paths}"
    fixed_paths = grep(skill_files(), re.compile(re.escape(FIXED_DRIVER_PATH)))
    assert not fixed_paths, f"fixed driver path in the skill: {fixed_paths}"


def test_hygiene_no_hardwired_model() -> None:
    """run_case hygiene_no_hardwired_model (test_hygiene.sh).

    The Bash case only scanned the ten-line ``hd`` shim; the Python driver keeps
    its logic in ``hdlib/*.py``, so the provider scan covers those and the skill
    Markdown as well.
    """
    hardwired = grep(python_sources() + markdown_sources(), HARDWIRED_MODEL)
    assert not hardwired, f"hardwired provider or model default: {hardwired}"
    defaults = grep([SKILL / "hd"], DEFAULT_MODEL)
    assert not defaults, f"DEFAULT_MODEL is not read from the environment: {defaults}"


def test_hygiene_driver_is_executable() -> None:
    """run_case hygiene_driver_is_executable (test_hygiene.sh).

    Covers the Python driver and the two Python fakes in ``tests/pyfake/``.
    """
    for name in ("hd", "tests/pyfake/pi"):
        path = SKILL / name
        assert os.access(path, os.X_OK), f"{name} is not executable"


def test_skill_dir_copied(hd_env: HdEnv) -> None:
    """run_case skill_dir_copied (test_skill_paths.sh)."""
    copy = copied_skill(hd_env.root / "elsewhere" / "skills" / "herdr-delegate")
    result = hd_env.hd("spawn", "w1", "worker", executable=copy / "hd")
    assert result.returncode == 0, result.output
    assert "spawned w1 role=worker" in result.output
    args = hd_env.start_args("w1")
    assert f"--append-system-prompt {copy / 'roles' / 'worker.md'}" in args
    assert f"--append-system-prompt {copy / 'roles' / '_envelope.md'}" in args
    assert str(hd_env.home / ".claude") not in args


def test_skill_dir_copies_advisor_role(hd_env: HdEnv) -> None:
    copy = copied_skill(hd_env.root / "elsewhere" / "advisor-skill")
    hd_env.write_config(
        {
            "default": {"harness": "pi", "model": "prov/m1"},
            "slots": {
                "advisor": {
                    "role": "advisor",
                    "harness": "pi",
                    "model": "prov/m1",
                    "fallback": [],
                }
            },
        }
    )
    result = hd_env.hd("spawn", "adv", "advisor", executable=copy / "hd")
    assert result.returncode == 0, result.output
    assert "spawned adv role=advisor" in result.output
    assert f"--append-system-prompt {copy / 'roles' / 'advisor.md'}" in hd_env.start_args("adv")


def test_advisor_role_prompt_contract() -> None:
    text = (SKILL / "roles" / "advisor.md").read_text(encoding="utf-8")
    for fragment in (
        "# Role: advisor",
        "## Framing",
        "## Options",
        "## Recommendation",
        "## Owner decisions",
        "One clear path",
        "STATUS: done",
        "STATUS: needs_decision",
        "ABSENT:",
        "two-way",
        "one-way",
        "falsification",
        "do nothing",
        "never authorize",
    ):
        assert fragment in text, f"roles/advisor.md: missing {fragment}"


def test_experimental_advisor_docs_contract() -> None:
    addon = (SKILL / "experimental" / "advisor.md").read_text(encoding="utf-8")
    for fragment in (
        '"fallback": []',
        "sidekick",
        "skeptic",
        "two failed",
        "idea gate",
        "STATUS",
    ):
        assert fragment in addon, f"experimental/advisor.md: missing {fragment}"
    brief = (SKILL / "experimental" / "advisor-brief.md").read_text(encoding="utf-8")
    for fragment in ("Inspect:", "Context:", "Goal:", "Constraints", "Fork:", "Option 0"):
        assert fragment in brief, f"experimental/advisor-brief.md: missing {fragment}"
    forbidden = [
        line
        for line in brief.splitlines()
        if line.startswith("Check:") or line.startswith("Scope:")
    ]
    assert not forbidden, f"experimental/advisor-brief.md grants a Check or Scope: {forbidden}"


def test_advisor_documented_in_skill_and_root_docs() -> None:
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    assert "`advisor`" in skill
    root = SKILL.parents[1]
    for name in ("README.md", "INSTALL.md"):
        path = root / name
        if path.is_file():
            assert "advisor" in path.read_text(encoding="utf-8"), f"{path}: missing advisor"


def test_ui_docs_contract() -> None:
    doc = (SKILL / "references" / "ui.md").read_text(encoding="utf-8")
    for fragment in (
        "proposal-only",
        "non-primary",
        "DESIGN.md",
        "ui-worker",
        "ui-critic",
        "task-specific browser smoke",
        "never merged",
        "missing named selectors",
        "exit 2",
        "omitted unnamed elements",
        "IA stop-gate",
        "rough IA skeleton",
        "owner approves the structure",
        "rejected twice",
        "<herdr-delegate skill dir>/experimental/style-diff.mjs",
    ):
        assert fragment in doc, f"references/ui.md: missing {fragment}"
    assert "Off by default" not in doc, "references/ui.md: still marked off by default"
    assert "does not detect missing elements" not in doc, (
        "references/ui.md: stale style-diff.mjs limit wording"
    )
    assert not (SKILL / "experimental" / "ui.md").exists(), "experimental/ui.md should be moved"


def test_designer_and_ui_critic_documented_in_skill_and_root_docs() -> None:
    skill = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    for role in ("designer", "ui-critic"):
        assert f"`{role}`" in skill, f"SKILL.md: missing {role}"
    root = SKILL.parents[1]
    for name in ("README.md", "INSTALL.md"):
        path = root / name
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            for role in ("designer", "ui-critic"):
                assert role in text, f"{path}: missing {role}"


def test_skill_dir_through_symlink(hd_env: HdEnv) -> None:
    """run_case skill_dir_through_symlink (test_skill_paths.sh)."""
    link = hd_env.root / "linked-herdr-delegate"
    link.symlink_to(SKILL)
    result = hd_env.hd("spawn", "w1", "scout", executable=link / "hd")
    assert result.returncode == 0, result.output
    assert "spawned w1 role=scout" in result.output
    assert "roles/scout.md" in hd_env.start_args("w1")


def frontmatter(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines and lines[0] == "---", f"{path}: missing frontmatter opening"
    for index, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return lines[1:index]
    raise AssertionError(f"{path}: unterminated frontmatter")


def scalar_value(lines: list[str], key: str, path: Path) -> str:
    prefix = f"{key}:"
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    raise AssertionError(f"{path}: missing {key}")


def test_local_frontmatter_contract() -> None:
    """Strict quoted-scalar frontmatter for herdr-delegate alone (D2)."""
    path = SKILL / "SKILL.md"
    lines = frontmatter(path)
    name = scalar_value(lines, "name", path)
    assert name == path.parent.name, f"{path}: name [{name}] does not match directory"
    assert NAME_PATTERN.fullmatch(name), f"{path}: name [{name}] is not lowercase-hyphenated"
    assert len(name) <= 64, f"{path}: name is longer than 64 characters"

    raw = scalar_value(lines, "description", path)
    assert raw.startswith('"') and raw.endswith('"') and len(raw) >= 2, (
        f"{path}: description must be a quoted scalar: {raw}"
    )
    description = raw[1:-1]
    assert '"' not in description, f"{path}: description has an inner quote"
    assert len(description) >= 20, f"{path}: description shorter than 20 characters"
    assert len(description) <= 180, (
        f"{path}: description is {len(description)} characters, limit 180"
    )

    bad: list[str] = []
    for line in lines:
        match = re.fullmatch(r"([a-z-]+): (.*)", line)
        if match is None:
            continue
        value = match.group(2)
        if value.startswith(('"', "'")):
            continue
        if ": " in value or " #" in value:
            bad.append(f"{path.name}: {line}")
    assert not bad, f"unquoted ': ' or ' #' in frontmatter breaks strict YAML parsers: {bad}"


def shell_run(
    script: Path, shell: str, env: HdEnv, overrides: dict[str, str | None] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [shell, str(script)],
        cwd=str(env.repo),
        env=env.child_env(overrides),
        capture_output=True,
        text=True,
    )


SESSION_SCRUB: dict[str, str | None] = {
    "HC_TERMINAL_ID": None,
    "HERDR_ENV": None,
    "HD_SESSION": None,
}
COMPACT_TRIGGERS: tuple[dict[str, str | None], ...] = (
    {**SESSION_SCRUB, "HERDR_ENV": "1"},
    {**SESSION_SCRUB, "HERDR_PANE_ID": None, "HC_TERMINAL_ID": "t2"},
    {**SESSION_SCRUB, "HERDR_PANE_ID": None, "HD_SESSION": "s1"},
)


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "scrubbed", [SESSION_SCRUB, {"HC_TERMINAL_ID": "", "HERDR_ENV": "", "HD_SESSION": ""}]
)
def test_compact_hook_is_silent_outside_herdr(
    hd_env: HdEnv, shell: str, scrubbed: dict[str, str | None]
) -> None:
    """on-compact.sh runtime contract: nothing to print when no session var is set."""
    copy = copied_skill(hd_env.root / "compact-outside")
    result = shell_run(copy / "on-compact.sh", shell, hd_env, scrubbed)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("trigger", COMPACT_TRIGGERS, ids=["herdr1", "herdr2", "explicit"])
def test_compact_hook_is_silent_without_a_roster(
    hd_env: HdEnv, shell: str, trigger: dict[str, str | None]
) -> None:
    """on-compact.sh runtime contract: an empty hd ls prints nothing."""
    copy = copied_skill(hd_env.root / "compact-empty")
    result = shell_run(copy / "on-compact.sh", shell, hd_env, trigger)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert result.stderr == ""


@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("trigger", COMPACT_TRIGGERS, ids=["herdr1", "herdr2", "explicit"])
def test_compact_hook_prints_roster_then_skill(
    hd_env: HdEnv, shell: str, trigger: dict[str, str | None]
) -> None:
    """on-compact.sh runtime contract: banner, roster, then this skill's SKILL.md."""
    copy = copied_skill(hd_env.root / "compact-roster")
    spawned = hd_env.hd("spawn", "w1", "worker", executable=copy / "hd", env=trigger)
    assert spawned.returncode == 0, spawned.output
    result = shell_run(copy / "on-compact.sh", shell, hd_env, trigger)
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    roster = "w1 worker idle ctx= model=prov/m1"
    expected = f"{BANNER}\n{roster}\n\n" + (copy / "SKILL.md").read_text(encoding="utf-8")
    assert result.stdout == expected
