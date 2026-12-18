#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STRONG_MARKERS = ("gpt", "claude", "opus", "sonnet")
START_MARKER = "<!-- journal-stats:start -->"
END_MARKER = "<!-- journal-stats:end -->"
KNOWN_ROLES = (
    "worker",
    "scout",
    "reviewer",
    "sidekick",
    "researcher",
    "advisor",
    "designer",
    "ui-critic",
)
KNOWN_CAUSES = ("check", "scope", "red", "claims")
MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


@dataclass(frozen=True)
class Stats:
    asks: int
    workers: int
    scouts: int
    reviewers: int
    sidekick: int
    researchers: int
    advisors: int
    cheap: int
    strong_workers: int
    strong_reviewers: int
    strong_advisors: int
    autofixed: int
    autofix_total: int
    decisions: int
    scoped: int
    outside: int
    start_date: str
    end_date: str
    designers: int = 0
    ui_critics: int = 0
    strong_designers: int = 0
    strong_ui_critics: int = 0
    strong_other: int = 0
    autofixed_by_role: Counter[str] = field(default_factory=Counter)
    decisions_by_role: Counter[str] = field(default_factory=Counter)
    autofix_causes: Counter[str] = field(default_factory=Counter)


def _default_journal() -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME")
    base = Path(cache_home) if cache_home else Path.home() / ".cache"
    return base / "herdr-delegate" / "journal.jsonl"


def _is_strong(model: object) -> bool:
    if not isinstance(model, str):
        return False
    lowered = model.lower()
    return any(marker in lowered for marker in STRONG_MARKERS)


def _is_decision(status: object) -> bool:
    if not isinstance(status, str):
        return False
    lowered = status.strip().lower()
    return "decision" in lowered or "решение" in lowered


def _breakdown(counts: Counter[str], order: Sequence[str]) -> str:
    return ", ".join(f"{label} {counts[label]}" for label in order if counts[label] > 0)


def _causes_for(rec: dict[str, Any]) -> set[str]:
    reasons = rec.get("autofix_reasons")
    if not isinstance(reasons, list):
        return {"unknown"}
    causes = {item for item in reasons if isinstance(item, str) and item in KNOWN_CAUSES}
    if not causes or any(not isinstance(item, str) or item not in KNOWN_CAUSES for item in reasons):
        causes.add("unknown")
    return causes


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            return int(stripped)
        except ValueError:
            return None
    return None


def _pct(part: int, whole: int) -> int:
    if whole <= 0:
        return 0
    return round(100 * part / whole)


def _format_date_range(start_iso: str, end_iso: str) -> tuple[str, str]:
    if not start_iso or not end_iso:
        return ("unknown", "unknown")
    sy, sm, sd = (int(part) for part in start_iso.split("-"))
    ey, em, ed = (int(part) for part in end_iso.split("-"))
    start_month = MONTHS[sm - 1]
    end_month = MONTHS[em - 1]
    if sy == ey:
        return (f"{sd} {start_month}", f"{ed} {end_month} {ey}")
    return (f"{sd} {start_month} {sy}", f"{ed} {end_month} {ey}")


def summarize(records: list[dict[str, Any]]) -> Stats:
    asks = 0
    workers = 0
    scouts = 0
    reviewers = 0
    sidekick = 0
    researchers = 0
    advisors = 0
    cheap = 0
    strong_workers = 0
    strong_reviewers = 0
    strong_advisors = 0
    autofixed = 0
    autofix_total = 0
    decisions = 0
    scoped = 0
    outside = 0
    designers = 0
    ui_critics = 0
    strong_designers = 0
    strong_ui_critics = 0
    strong_other = 0
    autofixed_by_role: Counter[str] = Counter()
    decisions_by_role: Counter[str] = Counter()
    autofix_causes: Counter[str] = Counter()
    dates: list[str] = []

    for rec in records:
        if rec.get("event") != "ask":
            continue
        asks += 1
        role = rec.get("role")
        role_key = role if isinstance(role, str) and role in KNOWN_ROLES else "other"
        if role == "worker":
            workers += 1
        elif role == "scout":
            scouts += 1
        elif role == "reviewer":
            reviewers += 1
        elif role == "sidekick":
            sidekick += 1
        elif role == "researcher":
            researchers += 1
        elif role == "advisor":
            advisors += 1
        elif role == "designer":
            designers += 1
        elif role == "ui-critic":
            ui_critics += 1

        if _is_strong(rec.get("model")):
            if role == "worker":
                strong_workers += 1
            elif role == "reviewer":
                strong_reviewers += 1
            elif role == "advisor":
                strong_advisors += 1
            elif role == "designer":
                strong_designers += 1
            elif role == "ui-critic":
                strong_ui_critics += 1
            else:
                strong_other += 1
        else:
            cheap += 1

        if "autofix" in rec and rec["autofix"] is not None:
            parsed = _parse_int(rec["autofix"])
            if parsed is not None:
                autofix_total += 1
                if parsed > 0:
                    autofixed += 1
                    autofixed_by_role[role_key] += 1
                    for cause in _causes_for(rec):
                        autofix_causes[cause] += 1

        if _is_decision(rec.get("status")):
            decisions += 1
            decisions_by_role[role_key] += 1

        scope = rec.get("scope")
        if isinstance(scope, list) and scope:
            scoped += 1
            outside_scope = rec.get("outside_scope")
            if isinstance(outside_scope, list) and outside_scope:
                outside += 1

        ts = rec.get("ts")
        if isinstance(ts, str) and len(ts) >= 10:
            dates.append(ts[:10])

    start_date = min(dates) if dates else ""
    end_date = max(dates) if dates else ""
    return Stats(
        asks=asks,
        workers=workers,
        scouts=scouts,
        reviewers=reviewers,
        sidekick=sidekick,
        researchers=researchers,
        advisors=advisors,
        cheap=cheap,
        strong_workers=strong_workers,
        strong_reviewers=strong_reviewers,
        strong_advisors=strong_advisors,
        autofixed=autofixed,
        autofix_total=autofix_total,
        decisions=decisions,
        scoped=scoped,
        outside=outside,
        start_date=start_date,
        end_date=end_date,
        designers=designers,
        ui_critics=ui_critics,
        strong_designers=strong_designers,
        strong_ui_critics=strong_ui_critics,
        strong_other=strong_other,
        autofixed_by_role=autofixed_by_role,
        decisions_by_role=decisions_by_role,
        autofix_causes=autofix_causes,
    )


def render(stats: Stats) -> str:
    start_str, end_str = _format_date_range(stats.start_date, stats.end_date)
    cheap_pct = _pct(stats.cheap, stats.asks)
    autofix_pct = _pct(stats.autofixed, stats.autofix_total)
    delegated = (
        f"- **{stats.asks}** delegated tasks: {stats.workers} to workers, "
        f"{stats.scouts} to scouts, {stats.reviewers} to reviewers, "
        f"{stats.sidekick} to the sidekick, {stats.researchers} to researchers, "
        f"{stats.advisors} to advisors"
    )
    if stats.designers or stats.ui_critics:
        delegated += f", {stats.designers} to designers, {stats.ui_critics} to ui-critics"
    delegated += "."
    strong = (
        f"{stats.strong_workers} worker tasks, {stats.strong_reviewers} reviews, "
        f"and {stats.strong_advisors} advisor consults"
    )
    if stats.designers or stats.ui_critics:
        strong += (
            f", {stats.strong_designers} designer tasks, "
            f"and {stats.strong_ui_critics} ui-critic consults"
        )
    strong_line = (
        f"- **{cheap_pct}%** ran on cheap models. Strong models ran the rest, including {strong}"
    )
    if stats.strong_other > 0:
        strong_line += f", {stats.strong_other} other tasks"
    strong_line += "."
    roles_order = [*KNOWN_ROLES, "other"]
    autofix_line = (
        f"- Tasks sent back at least once: **{stats.autofixed}** of {stats.autofix_total} "
        f"with auto-return data ({autofix_pct}%)."
    )
    autofix_roles = _breakdown(stats.autofixed_by_role, roles_order)
    if autofix_roles:
        autofix_line += f" By role: {autofix_roles}."
    causes = _breakdown(stats.autofix_causes, [*KNOWN_CAUSES, "unknown"])
    if causes:
        overlap_part = ""
        if sum(stats.autofix_causes.values()) > stats.autofixed:
            overlap_part = " (a task can have more than one cause)"
        autofix_line += f" Causes: {causes}{overlap_part}."
    decision_line = f"- Decision requests: **{stats.decisions}**."
    decision_roles = _breakdown(stats.decisions_by_role, roles_order)
    if decision_roles:
        decision_line += f" By role: {decision_roles}."
    lines = [
        f"`hd` writes one line per task to a local journal. From {start_str} to {end_str}:",
        "",
        delegated,
        strong_line,
        autofix_line,
        decision_line,
        (
            f"- In **{stats.outside}** of {stats.scoped} tasks with a Scope, "
            "`hd` flagged files changed outside it. Some were my own parallel edits: "
            "`hd` sees what changed, not who changed it."
        ),
    ]
    return "\n".join(lines) + "\n"


def replace_block(readme_text: str, block: str) -> str:
    start_idx = readme_text.find(START_MARKER)
    if start_idx == -1:
        raise ValueError(f"missing marker {START_MARKER}")
    after_start = readme_text.find("\n", start_idx)
    if after_start == -1:
        raise ValueError(f"missing newline after {START_MARKER}")
    content_start = after_start + 1
    end_idx = readme_text.find(END_MARKER, content_start)
    if end_idx == -1:
        raise ValueError(f"missing marker {END_MARKER}")
    if not block.endswith("\n"):
        block = block + "\n"
    return readme_text[:content_start] + block + readme_text[end_idx:]


def _load_journal(path: Path) -> tuple[list[dict[str, Any]], int]:
    records: list[dict[str, Any]] = []
    skipped = 0
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            parsed = json.loads(line)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if isinstance(parsed, dict):
            records.append(parsed)
        else:
            skipped += 1
    return records, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Summarize hd journal into a README block.")
    parser.add_argument("--journal", type=Path, default=_default_journal())
    parser.add_argument("--readme", type=Path, default=None)
    args = parser.parse_args(argv)

    journal_path: Path = args.journal
    if not journal_path.is_file():
        sys.stderr.write(f"journal_stats: journal not found: {journal_path}\n")
        return 2

    records, skipped = _load_journal(journal_path)
    if skipped > 0:
        sys.stderr.write(f"journal_stats: skipped {skipped} invalid lines\n")

    block = render(summarize(records))

    if args.readme is None:
        sys.stdout.write(block)
        return 0

    readme_path: Path = args.readme
    if not readme_path.is_file():
        sys.stderr.write(f"journal_stats: readme not found: {readme_path}\n")
        return 2

    original = readme_path.read_text(encoding="utf-8")
    try:
        updated = replace_block(original, block)
    except ValueError as err:
        sys.stderr.write(f"journal_stats: {err}\n")
        return 2

    readme_path.write_text(updated, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
