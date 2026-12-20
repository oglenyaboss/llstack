from __future__ import annotations

import json
import re
from pathlib import Path
from typing import cast

import pytest

ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = ROOT / "skills"
RISK_TIERS_FILE = ROOT / ".github" / "risk-tiers.yml"
EXPECTED_SKILLS = (
    "brief",
    "delivery",
    "discovery",
    "github-projects-api",
    "herdr-delegate",
    "planning",
    "pr-risk",
    "retro",
    "unslop",
)
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
TIERS = ("high", "low")
STRICT_SKILLS = ("herdr-delegate", "pr-risk", "brief", "discovery", "planning", "delivery")
DESCRIPTION_MIN = 20
DESCRIPTION_MAX = 180
STRICT_LINE = re.compile(r"[a-z-]+: (.*)\Z")
SKILL_FILES = sorted(SKILLS_DIR.glob("*/SKILL.md"))


def scalar(raw: str, source: str) -> str:
    value = raw.strip()
    if value.startswith(("'", '"')):
        quote = value[0]
        if len(value) < 2 or value[-1] != quote:
            raise AssertionError(f"{source}: unterminated quoted scalar: {raw}")
        if quote == '"':
            return cast(str, json.loads(value))
        decoded = value[1:-1].replace("''", "'")
        if "'" in decoded:
            raise AssertionError(f"{source}: invalid single-quoted scalar: {raw}")
        return decoded
    if " #" in value:
        value = value.split(" #", 1)[0].rstrip()
    if value.startswith(("|", ">")):
        raise AssertionError(f"{source}: block scalar is not a simple value: {raw}")
    return value


def frontmatter(path: Path) -> list[str]:
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines or lines[0] != "---":
        raise AssertionError(f"{path}: missing frontmatter opening")
    for index, line in enumerate(lines[1:], 1):
        if line.strip() == "---":
            return lines[1:index]
    raise AssertionError(f"{path}: unterminated frontmatter")


def required_field(lines: list[str], key: str, path: Path) -> str:
    prefix = f"{key}:"
    for line in lines:
        if line.startswith(prefix):
            value = scalar(line[len(prefix) :], str(path))
            if not value.strip():
                raise AssertionError(f"{path}: empty {key}")
            return value
    raise AssertionError(f"{path}: missing {key}")


def check_skill(path: Path) -> None:
    lines = frontmatter(path)
    name = required_field(lines, "name", path)
    if name != path.parent.name:
        raise AssertionError(f"{path}: name [{name}] does not match directory")
    if not NAME_PATTERN.fullmatch(name):
        raise AssertionError(f"{path}: name [{name}] is not lowercase-hyphenated")
    if len(name) > 64:
        raise AssertionError(f"{path}: name is longer than 64 characters")
    required_field(lines, "description", path)


def raw_field(lines: list[str], key: str, path: Path) -> str:
    prefix = f"{key}:"
    for line in lines:
        if line.startswith(prefix):
            return line[len(prefix) :].strip()
    raise AssertionError(f"{path}: missing {key}")


def strict_check_skill(path: Path) -> None:
    """The quoted-scalar frontmatter contract the Bash suite enforced."""
    lines = frontmatter(path)
    name = required_field(lines, "name", path)
    if name != path.parent.name:
        raise AssertionError(f"{path}: name [{name}] does not match directory")
    if not NAME_PATTERN.fullmatch(name):
        raise AssertionError(f"{path}: name [{name}] is not lowercase-hyphenated")
    if len(name) > 64:
        raise AssertionError(f"{path}: name is longer than 64 characters")

    described = raw_field(lines, "description", path)
    if len(described) < 2 or described[0] != '"' or described[-1] != '"':
        raise AssertionError(f"{path}: description must be a quoted scalar: {described}")
    description = described[1:-1]
    if '"' in description:
        raise AssertionError(f"{path}: description has an inner quote")
    if len(description) < DESCRIPTION_MIN:
        raise AssertionError(f"{path}: description shorter than {DESCRIPTION_MIN} characters")
    if len(description) > DESCRIPTION_MAX:
        raise AssertionError(
            f"{path}: description is {len(description)} characters, limit {DESCRIPTION_MAX}"
        )

    bad: list[str] = []
    for line in lines:
        match = STRICT_LINE.fullmatch(line)
        if match is None:
            continue
        value = match.group(1)
        if value.startswith(('"', "'")):
            continue
        if ": " in value or " #" in value:
            bad.append(f"{path.name}: {line}")
    if bad:
        raise AssertionError(
            f"unquoted ': ' or ' #' in frontmatter breaks strict YAML parsers: {bad}"
        )


def parse_risk_tiers(path: Path) -> dict[str, list[str]]:
    tiers: dict[str, list[str]] = {}
    current: str | None = None
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        source = f"{path}:{number}"
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            if current is None:
                raise AssertionError(f"{source}: list item outside a tier")
            pattern = scalar(line[1:], source)
            if not pattern:
                raise AssertionError(f"{source}: empty pattern")
            tiers[current].append(pattern)
            continue
        key, separator, rest = line.partition(":")
        if not separator:
            raise AssertionError(f"{source}: unsupported line: {raw}")
        if key not in TIERS:
            raise AssertionError(f"{source}: unsupported tier [{key}]")
        if key in tiers:
            raise AssertionError(f"{source}: duplicate tier [{key}]")
        if rest.strip() and not rest.strip().startswith("#"):
            raise AssertionError(f"{source}: unsupported tier line: {raw}")
        tiers[key] = []
        current = key
    if set(tiers) != set(TIERS):
        raise AssertionError(f"{path}: expected exactly the high and low tiers")
    return tiers


def test_all_skills_present() -> None:
    assert [path.parent.name for path in SKILL_FILES] == list(EXPECTED_SKILLS)


@pytest.mark.parametrize("skill_file", SKILL_FILES, ids=[p.parent.name for p in SKILL_FILES])
def test_skill_frontmatter(skill_file: Path) -> None:
    check_skill(skill_file)


@pytest.mark.parametrize("skill", STRICT_SKILLS)
def test_strict_frontmatter_contract(skill: str) -> None:
    """run_case frontmatter_contract (test_frontmatter.sh) for the stable skills."""
    strict_check_skill(SKILLS_DIR / skill / "SKILL.md")


def sample_skill(tmp_path: Path, described: str) -> Path:
    skill_dir = tmp_path / "sample"
    skill_dir.mkdir(exist_ok=True)
    path = skill_dir / "SKILL.md"
    path.write_text(f"---\nname: sample\ndescription: {described}\n---\n", encoding="utf-8")
    return path


def test_strict_frontmatter_rejects_an_unquoted_description(tmp_path: Path) -> None:
    path = sample_skill(tmp_path, "An unquoted description long enough.")
    with pytest.raises(AssertionError, match="quoted scalar"):
        strict_check_skill(path)


def test_strict_frontmatter_rejects_an_inner_quote(tmp_path: Path) -> None:
    path = sample_skill(tmp_path, '"A description with a "quote" inside."')
    with pytest.raises(AssertionError, match="inner quote"):
        strict_check_skill(path)


def test_strict_frontmatter_rejects_an_overlong_description(tmp_path: Path) -> None:
    path = sample_skill(tmp_path, '"' + "x" * (DESCRIPTION_MAX + 1) + '"')
    with pytest.raises(AssertionError, match="limit 180"):
        strict_check_skill(path)


def test_strict_frontmatter_rejects_unquoted_colon_space(tmp_path: Path) -> None:
    skill_dir = tmp_path / "sample"
    skill_dir.mkdir()
    path = skill_dir / "SKILL.md"
    path.write_text(
        '---\nname: sample\ndescription: "A long enough description for the check."\n'
        "license: Apache: 2.0\n---\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="strict YAML"):
        strict_check_skill(path)


def test_risk_tiers_config() -> None:
    assert RISK_TIERS_FILE.is_file()
    tiers = parse_risk_tiers(RISK_TIERS_FILE)
    assert all(tiers[tier] for tier in TIERS)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('"double quoted"', "double quoted"),
        ("'single quoted'", "single quoted"),
        ("unquoted scalar", "unquoted scalar"),
        ("with a # comment", "with a"),
    ],
)
def test_scalar_accepts_quoted_and_unquoted(raw: str, expected: str) -> None:
    assert scalar(raw, "test") == expected


@pytest.mark.parametrize("raw", ["", "   ", '""', "''"])
def test_scalar_rejects_empty(raw: str) -> None:
    assert not scalar(raw, "test")


def test_skill_description_must_not_be_empty(tmp_path: Path) -> None:
    skill_dir = tmp_path / "sample"
    skill_dir.mkdir()
    path = skill_dir / "SKILL.md"
    path.write_text("---\nname: sample\ndescription: ''\n---\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="empty description"):
        check_skill(path)


def test_skill_name_must_match_directory(tmp_path: Path) -> None:
    skill_dir = tmp_path / "sample"
    skill_dir.mkdir()
    path = skill_dir / "SKILL.md"
    path.write_text(
        "---\nname: different\ndescription: A long enough description.\n---\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="does not match directory"):
        check_skill(path)


def test_risk_tiers_reject_unknown_tier(tmp_path: Path) -> None:
    path = tmp_path / "risk-tiers.yml"
    path.write_text(
        "high:\n  - 'src/**'\nmedium:\n  - 'docs/**'\nlow:\n  - 'docs/**'\n",
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="unsupported tier"):
        parse_risk_tiers(path)
