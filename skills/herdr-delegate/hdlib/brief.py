from __future__ import annotations

import re

from . import config
from .errors import HdError

REQUIRED_SECTIONS = (
    "Goal",
    "Context",
    "Decisions",
    "Requirements",
    "Removes",
    "Traps",
    "Acceptance",
    "Scope",
    "Check",
)
SECTION_HEADER = re.compile(
    r"^(Goal|Context|Decisions|Requirements|Removes|Traps|Acceptance|Scope|Done when"
    r"|Check|Red|Brief):"
)
SEAM_LINE = re.compile(r"\s*(-\s*)?Seam:\s*\S")
TOKEN_SPLIT = re.compile(r"[^A-Za-z0-9_]")
REQUIREMENT_TOKEN = re.compile(r"R[0-9]+")
CASE_TOKEN = re.compile(r"R[0-9]+")
CHECK_LINE = re.compile(r"^Check:")
CHECK_FIELD = re.compile(r"^Check:")
RED_FIELD = re.compile(r"^Red:")
SCOPE_LINE = re.compile(r"^Scope:")
BACKTICK = re.compile(r"`[^`]*`")
BACKTICK_NONEMPTY = re.compile(r"`[^`]+`")
VALUE_FIELD = re.compile(r"`([^`]*)`.*")
TRIGGER = re.compile(r"^(Goal|Requirements|Acceptance):")
SPACE = " \t\n\r\v\f"
RED_SKIP = re.compile(r"^skip(?:\s|$|[(:—–])")
RED_GREEN = (
    re.compile(r"red\s*→\s*green"),
    re.compile(r"red\s*->\s*green"),
)
STUB_CHECKS = ("true", ":", "git diff --check")
STUB_PART = "--listTests"
FIX_BRIEF_HINT = "Fix the brief per the brief skill."


def is_red_skip(value: str) -> bool:
    return bool(RED_SKIP.match(value.strip(SPACE)))


def _field(brief: str, pattern: re.Pattern[str]) -> str:
    for line in brief.split("\n"):
        match = pattern.match(line)
        if match is None:
            continue
        value = line[match.end() :].lstrip(SPACE)
        quoted = VALUE_FIELD.match(value)
        if quoted:
            value = quoted.group(1)
        return value.rstrip(SPACE)
    return ""


def extract_check(brief: str) -> str:
    return _field(brief, CHECK_FIELD)


def extract_red(brief: str) -> str:
    return _field(brief, RED_FIELD)


def extract_red_followup(brief: str) -> str:
    for line in brief.split("\n"):
        match = RED_FIELD.match(line)
        if match is None:
            continue
        value = line[match.end() :].strip(SPACE)
        if is_red_skip(value):
            return value
        if not value.startswith("`"):
            return ""
        if value.startswith("``"):
            quoted_empty = VALUE_FIELD.match(value)
            if quoted_empty is not None and not quoted_empty.group(1).strip(SPACE):
                raise HdError("- Red command cannot be empty")
            return ""
        quoted = VALUE_FIELD.match(value)
        if quoted is None:
            return ""
        command = quoted.group(1).strip(SPACE)
        if not command:
            raise HdError("- Red command cannot be empty")
        if is_red_skip(command):
            return command
        if command in STUB_CHECKS or STUB_PART in command:
            raise HdError(f"- Red must run a real verification command (rejected stub: {command})")
        return command
    return ""


def extract_scope_paths(brief: str, *, multiline: bool = True) -> list[str]:
    if not multiline:
        paths: list[str] = []
        for line in brief.split("\n"):
            if SCOPE_LINE.match(line):
                for token in BACKTICK.findall(line):
                    path = token.strip("`")
                    if path.startswith("./"):
                        path = path[2:]
                    paths.append(path)
                break
        return paths
    paths = []
    in_scope = False
    seen_scope = False
    for line in brief.split("\n"):
        if SECTION_HEADER.match(line):
            if SCOPE_LINE.match(line) and not seen_scope:
                seen_scope = True
                in_scope = True
            elif in_scope:
                break
            else:
                continue
        elif not in_scope:
            continue
        for token in BACKTICK.findall(line):
            path = token.strip("`")
            if path.startswith("./"):
                path = path[2:]
            paths.append(path)
    return paths


def validate_readonly_brief(role: str, brief: str) -> None:
    lines = brief.split("\n")
    if role in config.BRIEF_NO_CHECK_ROLES and any(CHECK_LINE.match(line) for line in lines):
        raise HdError(
            f"Check: is not allowed for read-only role {role}; remove Check: from the brief"
        )
    if role == "ui-critic":
        validate_ui_critic_brief(brief)


def validate_ui_critic_brief(brief: str) -> None:
    for line in brief.split("\n"):
        if SCOPE_LINE.match(line):
            raise HdError(
                "Scope: is not allowed for ui-critic; ui-critic is read-only and"
                " evidence paths are not an editable Scope"
            )
        if RED_FIELD.match(line):
            raise HdError("Red: is not allowed for ui-critic; ui-critic is read-only")


def validate_designer_brief(brief: str) -> None:
    lines = brief.split("\n")
    if any(RED_FIELD.match(line) for line in lines):
        raise HdError("Red: is not allowed for designer; designer is proposal-only")
    scope_lines = [line for line in lines if SCOPE_LINE.match(line)]
    if not scope_lines:
        raise HdError("designer requires exactly one Scope: line with at least one backticked path")
    if len(scope_lines) > 1:
        raise HdError("designer requires exactly one Scope: line; remove the extra Scope: lines")
    scope_line = scope_lines[0]
    paths = [token.strip().strip("`") for token in BACKTICK.findall(scope_line)]
    paths = [path for path in paths if path]
    if not paths:
        raise HdError(
            "Scope: is empty for designer; designer requires a non-empty Scope:"
            " with at least one backticked path"
        )
    for path in paths:
        if path.startswith("/") or path.startswith("~"):
            raise HdError(f"Scope path {path} is not allowed for designer: absolute paths")
        if ".." in path.split("/"):
            raise HdError(f"Scope path {path} is not allowed for designer: parent escapes")
        normalized = path
        while normalized.startswith("./"):
            normalized = normalized[2:]
        if normalized in (".", ""):
            raise HdError(f"Scope path {path} is not allowed for designer: whole-repo wildcard")
        first_segment = normalized.split("/", 1)[0]
        if first_segment in (".", "..") or any(
            character in first_segment for character in "*?[]()\\"
        ):
            raise HdError(f"Scope path {path} is not allowed for designer: whole-repo wildcard")
    if any(CHECK_LINE.match(line) for line in lines):
        report = _validate_check(brief, extract_check(brief))
        if report:
            raise HdError(report)


def should_validate_worker_brief(
    role: str,
    brief: str,
    *,
    brief_from_file: bool,
    already_validated: bool,
) -> bool:
    if role != "worker" or already_validated:
        return False
    return brief_from_file or any(TRIGGER.match(line) for line in brief.split("\n"))


def _tokens(line: str) -> list[str]:
    return [token for token in TOKEN_SPLIT.split(line) if token]


def _count_case(line: str, covered: set[str]) -> bool:
    lowered = line.lower()
    for pattern in RED_GREEN:
        lowered = pattern.sub("", lowered)
    if "→" not in lowered and "->" not in lowered:
        return False
    for token in _tokens(line):
        if CASE_TOKEN.fullmatch(token):
            covered.add(token)
    return True


def _count_requirements(line: str, order: list[str], seen: set[str]) -> None:
    for token in _tokens(line):
        if REQUIREMENT_TOKEN.fullmatch(token) and token not in seen:
            seen.add(token)
            order.append(token)


def _validate_sections(brief: str) -> str:
    seen: set[str] = set()
    nonempty: set[str] = set()
    covered: set[str] = set()
    requirements: list[str] = []
    requirement_seen: set[str] = set()
    cases = 0
    seam_seen = False
    scope_seen = False
    scope_bad = False
    in_scope = False
    section = ""
    in_acceptance = False
    in_requirements = False
    for line in brief.split("\n"):
        header = SECTION_HEADER.match(line)
        if header:
            section = header.group(1)
            if section in REQUIRED_SECTIONS:
                seen.add(section)
            in_acceptance = section == "Acceptance"
            in_requirements = section == "Requirements"
            if section in ("Removes", "Traps"):
                value = line.split(":", 1)[1] if ":" in line else ""
                if value.strip(SPACE):
                    nonempty.add(section)
            in_scope = False
            if section == "Scope" and not scope_seen:
                scope_seen = True
                in_scope = True
                if not BACKTICK_NONEMPTY.search(line):
                    scope_bad = True
            if in_requirements:
                _count_requirements(line, requirements, requirement_seen)
            if in_acceptance and _count_case(line, covered):
                cases += 1
            continue
        if in_requirements:
            _count_requirements(line, requirements, requirement_seen)
        if in_acceptance:
            if _count_case(line, covered):
                cases += 1
            if SEAM_LINE.match(line):
                seam_seen = True
        if section in ("Removes", "Traps") and line.strip(SPACE):
            nonempty.add(section)
        if in_scope and BACKTICK_NONEMPTY.search(line):
            scope_bad = False

    missing = [name for name in REQUIRED_SECTIONS if name not in seen]
    empty = [
        name
        for name in REQUIRED_SECTIONS
        if name in ("Removes", "Traps") and name in seen and name not in nonempty
    ]
    report: list[str] = []
    if missing:
        report.append(f"- missing section(s) on their own line: {', '.join(missing)}")
    if empty:
        report.append(f"- empty section(s): {', '.join(empty)}")
    if scope_bad:
        report.append("- Scope needs at least one backticked path in the Scope: section")
    if "Acceptance" in seen and not seam_seen:
        report.append('- Acceptance needs a non-empty "Seam:" line')
    needed = max(len(requirements), 1)
    if cases < needed:
        report.append(
            f'- Acceptance needs at least {needed} "input → expected" case line(s)'
            f" (one per line), found {cases}"
        )
    absent = [name for name in requirements if name not in covered]
    if requirements and absent:
        report.append(
            f'- Acceptance missing "input → expected" case line(s) for: {", ".join(absent)}'
        )
    return "\n".join(report)


def _validate_check(brief: str, check: str) -> str:
    if not any(CHECK_LINE.match(line) for line in brief.split("\n")):
        return ""
    value = check.strip(SPACE)
    if not value:
        return "- Check command cannot be empty"
    if value in STUB_CHECKS or STUB_PART in value:
        return f"- Check must run a real verification command (rejected stub: {value})"
    return ""


def _validate_red(brief: str) -> str:
    if not any(RED_FIELD.match(line) for line in brief.split("\n")):
        return ""
    value = extract_red(brief).strip(SPACE)
    if not value:
        return "- Red command cannot be empty"
    if is_red_skip(value):
        return ""
    if value in STUB_CHECKS or STUB_PART in value:
        return f"- Red must run a real verification command (rejected stub: {value})"
    return ""


def validate_worker_brief(brief: str, check: str) -> None:
    report = _validate_sections(brief)
    red_report = _validate_red(brief)
    if red_report:
        report = f"{report}\n{red_report}" if report else red_report
    check_report = _validate_check(brief, check)
    if check_report:
        report = f"{report}\n{check_report}" if report else check_report
    if report:
        raise HdError(f"{report}\n{FIX_BRIEF_HINT}")
