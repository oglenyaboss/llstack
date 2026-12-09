from __future__ import annotations

import os
import re
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from review_pack import (  # noqa: E402
    DiffChunk,
    _patch_path,
    build_diff_section,
    extract_symbols,
    inline_within_budget,
    is_noisy,
)

SCRIPT = SCRIPTS_DIR / "review_pack.py"

TIERS = 'high:\n  - "src/**"\nlow:\n  - "docs/**"\n'

GIT_ENV: dict[str, str] = {
    **os.environ,
    "GIT_AUTHOR_NAME": "review pack test",
    "GIT_AUTHOR_EMAIL": "review-pack@example.com",
    "GIT_COMMITTER_NAME": "review pack test",
    "GIT_COMMITTER_EMAIL": "review-pack@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

HEADINGS = [
    "## 1. Risk & Changed Files",
    "## 2. Commits",
    "## 3. Recurring Findings & Spec",
    "## 4. Diff",
    "## 5. External Impact Map",
    "## 6. Doc Drift Candidates",
]

INDEX_PATTERN = re.compile(
    r"- `([^`]+)` \((high|medium|low), \+(\d+)/-(\d+)\) → `(.+):(\d+)-(\d+)`"
)


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, encoding="utf-8", env=GIT_ENV, check=False
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    return repo


def commit_file(repo: Path, name: str, content: str, message: str) -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(repo, "add", "--", name)
    git(repo, "commit", "-q", "-m", message)


def repo_with_tiers(tmp_path: Path) -> Path:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    git(repo, "checkout", "-q", "-b", "f")
    return repo


def run_cli(
    args: Sequence[str], cwd: Path, extra: Mapping[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        encoding="utf-8",
        env={**GIT_ENV, **(extra or {})},
        check=False,
    )


def section(pack: str, number: int) -> str:
    start = pack.index(f"## {number}.")
    end = pack.index(f"## {number + 1}.", start) if number < 6 else len(pack)
    return pack[start:end]


def line_of(text: str, needle: str) -> int:
    return next(index for index, line in enumerate(text.splitlines(), 1) if needle in line)


def diff_body(sec4: str) -> list[str]:
    return sec4.split("```diff\n", 1)[1].split("\n```", 1)[0].splitlines()


def test_r1_usage_errors_and_runtime_errors_exit_with_the_right_codes(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, "a.txt", "a\n", "a")

    for args in (
        ["--bogus"],
        ["--max-diff-lines", "0"],
        ["--max-diff-lines=-3"],
        ["--max-diff-lines", "abc"],
        ["--base"],
    ):
        result = run_cli(args, repo)
        assert result.returncode == 2, (args, result.stderr)
        assert "usage: python3 review_pack.py" in result.stderr

    clean = run_cli(["--base", "main"], repo)
    assert clean.returncode == 1
    assert "empty diff" in clean.stderr

    commit_file(repo, "new.txt", "x\n", "new")
    missing_spec = run_cli(["--base", "main", "--spec", "/nonexistent.md"], repo)
    assert missing_spec.returncode == 1
    assert "nonexistent.md" in missing_spec.stderr

    missing_config = run_cli(["--base", "main", "--config", "missing.yml"], repo)
    assert missing_config.returncode == 1
    assert "missing.yml" in missing_config.stderr


def test_r1_help_and_equals_syntax_are_supported(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/work.py", "def worker_task():\n    return 1\n", "work")

    help_result = run_cli(["--help"], repo)
    assert help_result.returncode == 0, help_result.stderr
    for flag in ("--base", "--config", "--out", "--spec", "--max-diff-lines"):
        assert flag in help_result.stdout

    result = run_cli(["--base=main", "--max-diff-lines=100"], repo)
    assert result.returncode == 0, result.stderr
    assert "## 1. Risk & Changed Files" in result.stdout


def test_r2_all_six_sections_and_tier_order(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/auth/alpha.py", "def alpha_feature():\n    return 1\n", "high")
    commit_file(repo, "app/beta.py", "def beta_feature():\n    return 2\n", "medium")
    commit_file(repo, "docs/gamma.md", "gamma docs note\n", "low")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    pack = out.read_text(encoding="utf-8")
    positions = [pack.index(heading) for heading in HEADINGS]
    assert positions == sorted(positions)

    risk = section(pack, 1)
    assert "Tier: high" in risk
    assert "- `src/auth/alpha.py`" in risk
    assert "- `app/beta.py`" in risk
    assert "- `docs/gamma.md`" in risk
    assert "git diff --stat" in risk

    sec4 = section(pack, 4)
    high = sec4.index("diff --git a/src/auth/alpha.py")
    medium = sec4.index("diff --git a/app/beta.py")
    low = sec4.index("diff --git a/docs/gamma.md")
    assert high < medium < low


def test_r2_missing_default_tiers_falls_back_to_unclassified(tmp_path: Path) -> None:
    parent = tmp_path / "plain"
    parent.mkdir()
    repo = temp_repo(parent)
    commit_file(repo, "seed.txt", "seed\n", "seed")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "app/new.py", "NEW_MARKER = 1\n", "new")
    out = tmp_path / "plain-pack.md"

    result = run_cli(["--base", "main", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    pack = out.read_text(encoding="utf-8")
    assert "unclassified (no .github/risk-tiers.yml)" in section(pack, 1)
    assert "- `app/new.py`" in section(pack, 1)
    assert "NEW_MARKER" in section(pack, 4)


def test_git_operations_use_repo_root_when_invoked_from_a_subdirectory(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "callers.py", "compute_billing_rate(1)\n", "callers")
    commit_file(repo, "docs/guide.md", "compute_billing_rate is documented here.\n", "guide")
    commit_file(repo, "sub/dir/keep.txt", "keep\n", "nested")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(
        repo,
        "src/billing.py",
        "def compute_billing_rate(rate):\n    return rate\n",
        "billing",
    )
    nested = repo / "sub" / "dir"

    result = run_cli(["--base", "main", "--out", "pack.md"], nested)
    assert result.returncode == 0, result.stderr
    pack_path = nested / "pack.md"
    assert pack_path.is_file()
    pack = pack_path.read_text(encoding="utf-8")
    assert "src/billing.py" in section(pack, 1)
    assert "billing" in section(pack, 2)
    assert "diff --git a/src/billing.py" in section(pack, 4)
    impact = section(pack, 5)
    assert "`compute_billing_rate` — 2 external usages" in impact
    assert "callers.py:1: compute_billing_rate(1)" in impact
    assert "docs/guide.md:1: compute_billing_rate is documented here." in impact
    assert "src/billing.py:" not in impact
    assert "docs/guide.md:1: compute_billing_rate is documented here." in section(pack, 6)


def test_r3_budget_spills_the_ordered_patch_with_exact_line_ranges(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(
        repo,
        "src/big.py",
        "".join(f"HIGH_VALUE_{index} = {index}\n" for index in range(40)),
        "large high",
    )
    commit_file(
        repo,
        "other/medium.py",
        "".join(f"MEDIUM_VALUE_{index} = {index}\n" for index in range(40)),
        "large medium",
    )
    commit_file(repo, "uv.lock", "".join(f"lock-line-{index}\n" for index in range(80)), "lock")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--max-diff-lines=25", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    pack = out.read_text(encoding="utf-8")
    risk = section(pack, 1)
    sec4 = section(pack, 4)
    assert "uv.lock" in risk
    assert "uv.lock" not in sec4

    patch = out.with_suffix(".diff.patch")
    patch_text = patch.read_text(encoding="utf-8")
    assert patch.is_file()
    assert "uv.lock" not in patch_text
    index_lines = [line for line in sec4.splitlines() if line.startswith("- `")]
    assert len(index_lines) == 2
    pattern = re.compile(r"- `([^`]+)` \((high|medium), \+(\d+)/-(\d+)\) → `(.+):(\d+)-(\d+)`")
    for line in index_lines:
        match = pattern.fullmatch(line)
        assert match is not None, line
        path, tier, _added, _deleted, patch_name, start, end = match.groups()
        assert patch_name == str(patch)
        assert tier in ("high", "medium")
        block = patch_text.splitlines()[int(start) - 1 : int(end)]
        assert block[0].startswith("diff --git")
        assert path in block[0]
        assert sum(item.startswith("diff --git") for item in block) == 1

    assert len(diff_body(sec4)) <= 25
    assert diff_body(sec4)[0].startswith("diff --git")
    assert f"(inlined 1 of 2 files; see {patch})" in sec4


def test_r3_budget_helper_selects_complete_chunks_and_truncates_only_the_first() -> None:
    inline, truncated, inlined = inline_within_budget([["a", "b"], ["c"]], 3)
    assert inline == ["a", "b", "c"]
    assert truncated is False
    assert inlined == 2
    inline, truncated, inlined = inline_within_budget([["1", "2"], ["3", "4"]], 3)
    assert inline == ["1", "2"]
    assert truncated is False
    assert inlined == 1
    inline, truncated, inlined = inline_within_budget([["1", "2", "3"], ["4"]], 2)
    assert inline == ["1", "2"]
    assert truncated is True
    assert inlined == 1


def test_r3_over_budget_inline_note_preserves_tier_priority() -> None:
    chunks = [
        DiffChunk(path="src/high.py", tier="high", lines=("+H",), added=1, deleted=0),
        DiffChunk(
            path="app/medium.py",
            tier="medium",
            lines=("+M1", "+M2", "+M3"),
            added=3,
            deleted=0,
        ),
        DiffChunk(path="docs/low.md", tier="low", lines=("+L",), added=1, deleted=0),
    ]

    sec4 = build_diff_section(chunks, 2, None)
    assert diff_body(sec4) == ["+H"]
    assert "(inlined 1 of 3 files; pass --out)" in sec4


def test_r3_patch_path_is_a_sibling_for_suffixed_and_plain_outputs(tmp_path: Path) -> None:
    assert _patch_path(tmp_path / "review-pack.md") == tmp_path / "review-pack.diff.patch"
    assert _patch_path(tmp_path / "review-pack") == tmp_path / "review-pack.diff.patch"


def test_r4_impact_map_extracts_public_symbols_filters_private_and_caps_matches(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    callers = "".join(f"compute_billing_rate({index})\n" for index in range(12))
    callers += "resolveTenant('acme')\n"
    commit_file(repo, "callers.py", callers, "callers")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(
        repo,
        "src/billing.py",
        "def compute_billing_rate(rate):\n"
        "    return rate\n"
        "def _private_helper():\n"
        "    return 1\n"
        "def test_rate():\n"
        "    return 2\n",
        "billing",
    )
    commit_file(
        repo,
        "web/tenant.ts",
        "export function resolveTenant(id: string) { return id; }\n",
        "tenant",
    )
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    impact = section(out.read_text(encoding="utf-8"), 5)

    assert "`compute_billing_rate` — 12 external usages" in impact
    assert "`resolveTenant` — 1 external usages" in impact
    assert f"callers.py:{line_of(callers, 'resolveTenant')}: resolveTenant" in impact
    assert "callers.py:1: compute_billing_rate(0)" in impact
    assert "... +4 more" in impact
    assert "_private_helper" not in impact
    assert "test_rate" not in impact
    assert "src/billing.py:" not in impact
    assert "web/tenant.ts:" not in impact


def test_r4_extract_symbols_helper_covers_python_ts_go_and_rust() -> None:
    assert extract_symbols(
        "src/x.py",
        [
            "+++ b/src/x.py",
            "+def compute_billing_rate(rate):",
            "-def _private_helper():",
            "+def test_rate():",
            "+async def publish_event():",
            " def context_symbol():",
            "@@ -1,2 +1,2 @@ def outer_symbol():",
            "+# def commented_out():",
            '+value = "# def string_symbol():"',
        ],
    ) == ["compute_billing_rate", "publish_event"]
    assert extract_symbols(
        "x.ts",
        [
            "+// export function fakeFunction() {}",
            "+export default async function resolveTenant(id) {}",
        ],
    ) == ["resolveTenant"]
    assert extract_symbols(
        "x.go",
        [
            "+// func FakeServer() {}",
            "+func NewServer() {}",
            "+type Config struct {}",
            "+func helper() {}",
        ],
    ) == ["NewServer", "Config"]
    assert extract_symbols(
        "x.rs",
        [
            "+// pub fn fake_thing() {}",
            "+pub(crate) async fn publish_event() {}",
            "+pub const MAX_VALUE: usize = 1;",
        ],
    ) == ["publish_event", "MAX_VALUE"]
    assert extract_symbols("README.md", ["+def compute_billing_rate():"]) == []


def test_r5_doc_drift_skips_research_and_unmatched_prose(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    guide = "Guide\ncompute_billing_rate is called here.\nPROSE_UNIQUE_NEVER_MATCH\n"
    commit_file(repo, "docs/guide.md", guide, "guide")
    commit_file(
        repo, "docs/research/notes.md", "compute_billing_rate noted in research.\n", "notes"
    )
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(
        repo, "src/billing.py", "def compute_billing_rate(rate):\n    return rate\n", "billing"
    )
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    drift = section(out.read_text(encoding="utf-8"), 6)
    assert f"docs/guide.md:{line_of(guide, 'compute_billing_rate')}:" in drift
    assert "docs/research/notes.md" not in drift
    assert "PROSE_UNIQUE_NEVER_MATCH" not in drift
    assert len(drift.splitlines()) <= 40


def test_r6_recurring_inline_long_spec_summary_and_generic_docs_are_absent(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    recurring = "".join(f"Recurring finding {index}\n" for index in range(10))
    commit_file(repo, "docs/agents/recurring-findings.md", recurring, "recurring")
    commit_file(repo, "README.md", "README UNIQUE GENERIC CONTENT\n", "readme")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "src/work.py", "def worker_task():\n    return 1\n", "work")
    spec_lines = []
    for index in range(180):
        number = index + 1
        if number in (1, 50, 179):
            spec_lines.append(f"# Heading {number}")
        else:
            spec_lines.append(f"SPEC BODY SECRET {number}")
    spec = tmp_path / "spec.md"
    spec.write_text("\n".join(spec_lines) + "\n", encoding="utf-8")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--spec", str(spec), "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    context = section(out.read_text(encoding="utf-8"), 3)
    assert "Recurring finding 9" in context
    assert str(spec) in context
    assert "180 lines, headings only" in context
    assert "Heading 50" in context
    assert "SPEC BODY SECRET" not in context
    assert "README UNIQUE GENERIC CONTENT" not in context


@pytest.mark.parametrize(
    "path",
    [
        "uv.lock",
        "sub/Cargo.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "go.sum",
        "assets/app.min.js",
        "assets/app.min.css",
        "tests/snapshot.snap",
        "src/value.generated.ts",
        "api/service.pb.go",
    ],
)
def test_d4_noisy_and_generated_patterns_are_recognized(path: str) -> None:
    assert is_noisy(path)


def test_r4_impact_section_is_capped_at_120_lines(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    symbols = [f"symbol_{index:02d}" for index in range(15)]
    callers = "".join(f"{symbol}({index})\n" for symbol in symbols for index in range(10))
    commit_file(repo, "callers.py", callers, "callers")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(
        repo,
        "src/many.py",
        "".join(f"def {symbol}():\n    return 1\n" for symbol in symbols),
        "many symbols",
    )

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    impact = section(result.stdout, 5)
    assert len(impact.rstrip("\n").splitlines()) <= 120
    assert "section truncated at 120 lines" in impact


def test_r5_doc_drift_section_is_capped_at_40_lines(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    guide = "".join(f"compute_billing_rate note {index}\n" for index in range(50))
    commit_file(repo, "docs/guide.md", guide, "guide")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(
        repo, "src/billing.py", "def compute_billing_rate(rate):\n    return rate\n", "billing"
    )

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    drift = section(result.stdout, 6)
    assert len(drift.rstrip("\n").splitlines()) == 40
    assert "section truncated at 40 lines" in drift


def test_binary_file_and_zero_caller_symbol_finish_cleanly(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    binary = repo / "assets" / "blob.bin"
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_bytes(bytes(range(256)))
    git(repo, "add", "--", "assets/blob.bin")
    commit_file(repo, "src/lonely.py", "def lonely_function():\n    return 1\n", "lonely and blob")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    impact = section(result.stdout, 5)
    assert "`lonely_function` — 0 external usages" in impact


def test_symlinked_recurring_findings_file_is_ignored(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    outside = tmp_path / "outside-recurring.md"
    outside.write_text("OUTSIDE_RECURRING_SECRET\n", encoding="utf-8")
    agents = repo / "docs" / "agents"
    agents.mkdir(parents=True)
    (agents / "recurring-findings.md").symlink_to(outside)
    git(repo, "add", "--", "docs/agents/recurring-findings.md")
    git(repo, "commit", "-q", "-m", "link recurring findings")
    commit_file(repo, "src/work.py", "def worker_task():\n    return 1\n", "work")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    context = section(result.stdout, 3)
    recurring = context.split("Spec:", 1)[0]
    assert "Recurring findings:" in recurring
    assert "none" in recurring
    assert "OUTSIDE_RECURRING_SECRET" not in context


def test_symlinked_recurring_findings_parent_directory_is_ignored(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    outside = tmp_path / "outside-agents"
    outside.mkdir()
    (outside / "recurring-findings.md").write_text("OUTSIDE_AGENTS_SECRET\n", encoding="utf-8")
    (repo / "docs").mkdir()
    (repo / "docs" / "agents").symlink_to(outside)
    git(repo, "add", "--", "docs/agents")
    git(repo, "commit", "-q", "-m", "link agents dir")
    commit_file(repo, "src/work.py", "def worker_task():\n    return 1\n", "work")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    context = section(result.stdout, 3)
    recurring = context.split("Spec:", 1)[0]
    assert "Recurring findings:" in recurring
    assert "none" in recurring
    assert "OUTSIDE_AGENTS_SECRET" not in context


def test_committed_changes_are_packed_even_when_reverted_in_working_tree(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "src/change.py", "BASE = 1\n", "base")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "src/change.py", "BASE = 1\nCOMMITTED_ONLY = 1\n", "committed change")
    (repo / "src" / "change.py").write_text("BASE = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    assert "COMMITTED_ONLY = 1" in section(result.stdout, 4)


def test_pure_rename_keeps_both_sides_and_numstat_counts(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "src/high.py", "VALUE = 1\n", "source")
    commit_file(repo, "src/count.py", "VALUE = 1\n", "count base")
    commit_file(repo, "docs/high.md", "high marker\n", "old rename path docs")
    git(repo, "checkout", "-q", "-b", "f")
    git(repo, "mv", "src/high.py", "moved.py")
    git(repo, "commit", "-q", "-m", "rename")
    commit_file(repo, "src/count.py", "VALUE = 1\n++count;\n--count;\n", "increment and decrement")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--max-diff-lines=1", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    pack = out.read_text(encoding="utf-8")
    risk = section(pack, 1)
    sec4 = section(pack, 4)
    assert "Tier: high" in risk
    assert "- `src/high.py -> moved.py`" in risk
    assert "- `src/high.py -> moved.py` (high, +0/-0)" in sec4
    assert "- `src/count.py` (high, +2/-0)" in sec4

    assert "docs/high.md:1:" in section(pack, 6)

    patch = out.with_suffix(".diff.patch").read_bytes()
    assert b"rename from src/high.py" in patch
    assert b"rename to moved.py" in patch
    assert b"new file mode" not in patch


def test_headings_are_capped_with_omission_notice(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/work.py", "def worker_task():\n    return 1\n", "work")
    spec = tmp_path / "spec.md"
    spec.write_text("".join(f"# Heading {number}\n" for number in range(1, 501)), encoding="utf-8")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--spec", str(spec), "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    context = section(out.read_text(encoding="utf-8"), 3)
    assert "... +441 more headings omitted" in context
    assert len(context.rstrip("\n").split("\n")) <= 80


def test_literal_pathspecs_isolate_glob_like_filenames(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "src/[id].ts", "const id = 1;\n", "bracket base")
    commit_file(repo, "src/i.ts", "const i = 1;\n", "plain base")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "src/[id].ts", "const id = 2;\n", "bracket edit")
    commit_file(repo, "src/i.ts", "const i = 2;\n", "plain edit")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--max-diff-lines=1", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    sec4 = section(out.read_text(encoding="utf-8"), 4)
    patch_path = out.with_suffix(".diff.patch")
    patch_bytes = patch_path.read_bytes()
    assert patch_bytes.count(b"diff --git a/src/i.ts b/src/i.ts") == 1

    patch_lines = patch_bytes.decode("utf-8", "replace").split("\n")
    index_lines = [line for line in sec4.splitlines() if line.startswith("- `")]
    assert len(index_lines) == 2
    for line in index_lines:
        match = INDEX_PATTERN.fullmatch(line)
        assert match is not None, line
        path, _tier, _added, _deleted, patch_name, start, end = match.groups()
        assert patch_name == str(patch_path)
        block = patch_lines[int(start) - 1 : int(end)]
        assert block[0].startswith("diff --git")
        assert path in block[0]
        assert sum(item.startswith("diff --git") for item in block) == 1


def test_crlf_and_u2028_patch_bytes_are_exact(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    path = repo / "assets" / "page.txt"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old\r\n")
    git(repo, "add", "--", "assets/page.txt")
    git(repo, "commit", "-q", "-m", "crlf base")
    git(repo, "checkout", "-q", "-b", "f")
    path.write_bytes("new\u2028text\r\n".encode("utf-8"))
    git(repo, "add", "--", "assets/page.txt")
    git(repo, "commit", "-q", "-m", "unicode and crlf")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--max-diff-lines=1", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    patch_path = out.with_suffix(".diff.patch")
    applied = subprocess.run(
        ["git", "apply", "-R", "--check", str(patch_path)],
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        env=GIT_ENV,
        check=False,
    )
    assert applied.returncode == 0, applied.stderr

    sec4 = section(out.read_text(encoding="utf-8"), 4)
    index_lines = [line for line in sec4.splitlines() if line.startswith("- `")]
    assert len(index_lines) == 1
    match = INDEX_PATTERN.fullmatch(index_lines[0])
    assert match is not None, index_lines[0]
    _path, _tier, _added, _deleted, patch_name, start, end = match.groups()
    assert patch_name == str(patch_path)
    raw = patch_path.read_bytes()
    assert int(start) == 1
    assert int(end) == raw.count(b"\n")
    assert b"\r\n" in raw
    assert "\u2028".encode("utf-8") in raw
    block = raw.split(b"\n")[int(start) - 1 : int(end)]
    assert block[0].startswith(b"diff --git")
    assert sum(item.startswith(b"diff --git") for item in block) == 1
    assert any("\u2028".encode("utf-8") in item for item in block)


def test_grep_parses_colon_paths_and_unicode_filenames(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "app:call.py", "unicode_helper()\n", "caller")
    commit_file(repo, "docs/notes-è.md", "notes-è documented here.\n", "unicode docs")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "src/è.py", "def unicode_helper():\n    return 1\n", "definition")
    commit_file(repo, "src/notes-è.txt", "notes-è\n", "unicode needle source")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    impact = section(pack, 5)
    assert "`unicode_helper` — 1 external usages" in impact
    assert "app:call.py:1: unicode_helper()" in impact
    assert "src/è.py:" not in impact
    assert "docs/notes-è.md:1:" in section(pack, 6)


def test_r1_local_gitattributes_cannot_hide_committed_source_hunks(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/a.py", "COMMITTED_MARKER = 1\n", "committed source")
    (repo / ".gitattributes").write_text("*.py -diff\n", encoding="utf-8")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    assert "COMMITTED_MARKER = 1" in section(result.stdout, 4)


def test_r2_automatic_inputs_come_from_committed_head_blobs(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(
        repo,
        "docs/agents/recurring-findings.md",
        "COMMITTED_NOTE\n",
        "committed recurring findings",
    )
    commit_file(repo, "src/a.py", "VALUE = 1\n", "committed source")
    (repo / ".github" / "risk-tiers.yml").write_text('low: ["src/**"]\n', encoding="utf-8")
    (repo / "docs" / "agents" / "recurring-findings.md").write_text(
        "LOCAL_NOTE\n", encoding="utf-8"
    )

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    assert "Tier: high" in section(pack, 1)
    assert "Tier: low" not in pack
    assert "COMMITTED_NOTE" in section(pack, 3)
    assert "LOCAL_NOTE" not in pack


def test_r2_symlinked_default_tier_table_is_ignored(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    outside = tmp_path / "outside-tiers.yml"
    outside.write_text('high: ["src/**"]\n', encoding="utf-8")
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").symlink_to(outside)
    git(repo, "add", "--", ".github/risk-tiers.yml")
    git(repo, "commit", "-q", "-m", "link tiers")
    commit_file(repo, "src/a.py", "VALUE = 1\n", "source")

    result = run_cli(["--base", "HEAD~1"], repo)
    assert result.returncode == 0, result.stderr
    assert "unclassified" in section(result.stdout, 1)


def test_r3_file_to_directory_rename_patch_has_no_siblings_or_lockfile(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "docs/guide", "old guide\n", "guide file")
    git(repo, "checkout", "-q", "-b", "f")
    git(repo, "rm", "-q", "docs/guide")
    commit_file(repo, "docs/guide/README.md", "# guide\n", "moved guide")
    commit_file(repo, "docs/guide/notes.md", "note\n", "new notes")
    commit_file(repo, "docs/guide/package-lock.json", "{}", "new lockfile")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--max-diff-lines=1", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    patch = out.with_suffix(".diff.patch")
    patch_bytes = patch.read_bytes()
    assert patch_bytes.count(b"diff --git a/docs/guide/notes.md") == 1
    assert b"package-lock.json" not in patch_bytes
    applied = subprocess.run(
        ["git", "apply", "-R", "--check", str(patch)],
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        env=GIT_ENV,
        check=False,
    )
    assert applied.returncode == 0, applied.stderr


def test_r3_typechange_headers_are_one_chunk(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "target", "target\n", "target")
    commit_file(repo, "x", "regular content\n", "regular file")
    git(repo, "checkout", "-q", "-b", "f")
    git(repo, "rm", "-q", "x")
    (repo / "x").symlink_to("target")
    git(repo, "add", "--", "x")
    git(repo, "commit", "-q", "-m", "typechange")
    out = tmp_path / "pack.md"

    result = run_cli(["--base", "main", "--max-diff-lines=1", "--out", str(out)], repo)
    assert result.returncode == 0, result.stderr
    sec4 = section(out.read_text(encoding="utf-8"), 4)
    index_lines = [line for line in sec4.splitlines() if line.startswith("- `")]
    assert len(index_lines) == 1
    patch = out.with_suffix(".diff.patch").read_bytes()
    assert patch.count(b"diff --git a/x b/x") == 2
    assert b"deleted file mode 100644" in patch
    assert b"new file mode 120000" in patch


def test_r4_literal_pathspecs_environment_still_produces_the_diff(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/a.py", "VALUE = 1\n", "source")

    result = run_cli(["--base", "main"], repo, extra={"GIT_LITERAL_PATHSPECS": "1"})
    assert result.returncode == 0, result.stderr
    assert "diff --git a/src/a.py b/src/a.py" in section(result.stdout, 4)


def test_r5_clean_rename_stays_high_in_the_review_pack(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "src/high.py", "VALUE = 1\n", "high source")
    git(repo, "checkout", "-q", "-b", "f")
    (repo / "docs").mkdir()
    git(repo, "mv", "src/high.py", "docs/low.py")
    git(repo, "commit", "-q", "-m", "rename to docs")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    assert "Tier: high" in section(result.stdout, 1)


def test_r6_newline_in_caller_filename_is_parsed_and_escaped(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "call\ner.py", "newline_symbol()\n", "caller")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "src/def\nined.py", "def newline_symbol():\n    return 1\n", "definition")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    impact = section(pack, 5)
    assert "`newline_symbol` — 1 external usages" in impact
    assert r"call\ner.py:1: newline_symbol()" in impact
    assert r"src/def\nined.py:" not in impact
    assert r"src/def\nined.py" in section(pack, 1)
    assert r"src/def\nined.py" in section(pack, 4)
    for number in (1, 4, 5, 6):
        assert "call\ner.py" not in section(pack, number)
        assert "src/def\nined.py" not in section(pack, number)


def test_r7_untracked_head_file_does_not_break_pack_generation(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/a.py", "VALUE = 1\n", "source")
    (repo / "HEAD").write_text("not a revision\n", encoding="utf-8")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    assert "src/a.py" in section(pack, 1)
    assert "diff --git a/src/a.py b/src/a.py" in section(pack, 4)


def test_worktree_r1_packs_staged_unstaged_and_untracked_excluding_ignored(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, ".gitignore", "ignored.py\n", "ignore ignored.py")
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    git(repo, "checkout", "-q", "-b", "f")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "src" / "staged.py").write_text("STAGED = 1\n", encoding="utf-8")
    git(repo, "add", "--", "src/staged.py")
    (repo / "src" / "new_mod.py").write_text("def compute_tax():\n    return 1\n", encoding="utf-8")
    (repo / "ignored.py").write_text("IGNORED = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    positions = [pack.index(heading) for heading in HEADINGS]
    assert positions == sorted(positions)
    risk = section(pack, 1)
    assert "Tier: high" in risk
    for path in ("src/app.py", "src/staged.py", "src/new_mod.py"):
        assert f"- `{path}`" in risk
    assert "ignored.py" not in risk
    sec4 = section(pack, 4)
    for path in ("src/app.py", "src/staged.py", "src/new_mod.py"):
        assert f"diff --git a/{path} b/{path}" in sec4
    assert "+def compute_tax():" in sec4
    assert "ignored.py" not in sec4
    assert "none (working tree changes only)" in section(pack, 2)


def test_worktree_r2_does_not_mutate_real_index(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    (repo / "src" / "new_mod.py").write_text("NEW = 1\n", encoding="utf-8")
    index_path = repo / ".git" / "index"
    index_before = index_path.read_bytes()

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert index_path.read_bytes() == index_before
    status = git(repo, "status", "--porcelain")
    assert "?? src/new_mod.py" in status.splitlines()
    assert not any(line.startswith(" A") for line in status.splitlines())


def test_worktree_r3_searches_live_tree_in_impact_and_doc_drift(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "lib/caller.py", "VALUE = 1\nunique_wt_helper()\n", "caller base")
    commit_file(repo, "docs/guide.md", "guide\nunique_wt_helpers are handy.\n", "guide base")
    commit_file(repo, "lib/in_diff.py", "VALUE = 1\n", "in-diff base")
    commit_file(repo, "docs/changed.md", "changed guide\n", "changed base")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "lib/caller.py", "VALUE = 1\n", "remove helper call")
    commit_file(repo, "docs/guide.md", "guide\n", "remove helper mention")
    (repo / "lib" / "caller.py").write_text("VALUE = 1\nunique_wt_helper()\n", encoding="utf-8")
    (repo / "docs" / "guide.md").write_text(
        "guide\nunique_wt_helpers are handy.\n", encoding="utf-8"
    )
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "new_mod.py").write_text(
        "def unique_wt_helper():\n    return 1\n", encoding="utf-8"
    )
    (repo / "lib" / "in_diff.py").write_text("VALUE = 1\nunique_wt_helper()\n", encoding="utf-8")
    (repo / "docs" / "changed.md").write_text(
        "changed guide\nunique_wt_helper too.\n", encoding="utf-8"
    )

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    impact = section(pack, 5)
    assert "`unique_wt_helper` — 1 external usages" in impact
    assert "lib/caller.py" in impact
    assert "lib/in_diff.py" not in impact
    assert "src/new_mod.py" not in impact
    drift = section(pack, 6)
    assert "docs/guide.md" in drift
    assert "docs/changed.md" not in drift


def test_worktree_r3_reads_tiers_and_recurring_from_working_tree(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "docs/agents/recurring-findings.md", "COMMITTED_NOTE\n", "recurring")
    commit_file(repo, "src/a.py", "VALUE = 1\n", "source base")
    git(repo, "checkout", "-q", "-b", "f")
    (repo / "src" / "a.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / ".github" / "risk-tiers.yml").write_text(
        'high: []\nlow:\n  - "src/**"\n', encoding="utf-8"
    )
    (repo / "docs" / "agents" / "recurring-findings.md").write_text(
        "LOCAL_NOTE\n", encoding="utf-8"
    )

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    pack = result.stdout
    low_block = section(pack, 1).split("\nlow:\n", 1)[1]
    assert "- `src/a.py`" in low_block
    context = section(pack, 3)
    assert "LOCAL_NOTE" in context
    assert "COMMITTED_NOTE" not in context


def test_worktree_r4_linked_worktree_with_empty_untracked_file(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, ".gitignore", "forced.py\n", "ignore forced.py")
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    linked = tmp_path / "linked-wt"
    git(repo, "worktree", "add", "-q", "--detach", str(linked), "HEAD")
    (linked / "src" / "empty.py").write_bytes(b"")
    (linked / "src" / "real.py").write_text("REAL = 1\n", encoding="utf-8")
    (linked / "forced.py").write_text("FORCED = 1\n", encoding="utf-8")
    git(linked, "add", "-f", "--", "forced.py")
    linked_index_rel = Path(git(linked, "rev-parse", "--git-path", "index").strip())
    linked_index = linked_index_rel if linked_index_rel.is_absolute() else linked / linked_index_rel
    linked_index_before = linked_index.read_bytes()

    result = run_cli(["--base", "main", "--worktree"], linked)
    assert result.returncode == 0, result.stderr
    risk = section(result.stdout, 1)
    assert "- `src/empty.py`" in risk
    assert "- `src/real.py`" in risk
    assert "- `forced.py`" in risk
    assert "diff --git a/forced.py b/forced.py" in section(result.stdout, 4)
    assert linked_index.read_bytes() == linked_index_before


def test_worktree_r5_rejects_equals_value_and_default_ignores_working_tree(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    git(repo, "checkout", "-q", "-b", "f")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
    (repo / "src" / "new_mod.py").write_text("NEW = 1\n", encoding="utf-8")

    rejected = run_cli(["--worktree=1", "--base", "main"], repo)
    assert rejected.returncode == 2
    assert "usage: python3 review_pack.py" in rejected.stderr

    default = run_cli(["--base", "main"], repo)
    assert default.returncode == 1
    assert "empty diff" in default.stderr


def test_worktree_commits_section_notes_working_tree_changes_with_commits(
    tmp_path: Path,
) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "committed change")
    (repo / "src" / "new_mod.py").write_text("NEW = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    sec2 = section(result.stdout, 2)
    assert "committed change" in sec2
    assert "(includes working tree changes)" in sec2


def test_worktree_r1_symlinked_recurring_file_is_ignored(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    outside = tmp_path / "outside-recurring.md"
    outside.write_text("OUTSIDE_RECURRING_MARKER\n", encoding="utf-8")
    (repo / "docs" / "agents").mkdir(parents=True)
    (repo / "docs" / "agents" / "recurring-findings.md").symlink_to(outside)
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert "OUTSIDE_RECURRING_MARKER" not in result.stdout
    recurring = section(result.stdout, 3).split("Spec:", 1)[0]
    assert "none" in recurring


def test_worktree_r1_symlinked_tiers_and_recurring_parent_dir_are_ignored(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    git(repo, "checkout", "-q", "-b", "f")
    outside_tiers = tmp_path / "outside-tiers.yml"
    outside_tiers.write_text('high: ["src/**"]\nOUTSIDE_TIERS_MARKER\n', encoding="utf-8")
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").symlink_to(outside_tiers)
    outside_agents = tmp_path / "outside-agents"
    outside_agents.mkdir()
    (outside_agents / "recurring-findings.md").write_text(
        "OUTSIDE_AGENTS_MARKER\n", encoding="utf-8"
    )
    (repo / "docs").mkdir()
    (repo / "docs" / "agents").symlink_to(outside_agents)
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert "OUTSIDE_AGENTS_MARKER" not in result.stdout
    assert "OUTSIDE_TIERS_MARKER" not in result.stdout
    assert "unclassified" in section(result.stdout, 1)
    recurring = section(result.stdout, 3).split("Spec:", 1)[0]
    assert "none" in recurring


def test_worktree_r2_racy_same_size_edit_is_detected_with_and_without_untracked(
    tmp_path: Path,
) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", TIERS, "tiers")
    git(repo, "config", "core.trustctime", "false")
    path = repo / "base"
    path.write_text("BASE\n", encoding="utf-8")
    past_ns = path.stat().st_mtime_ns - 60_000_000_000
    os.utime(path, ns=(past_ns, past_ns))
    git(repo, "add", "--", "base")
    git(repo, "commit", "-q", "-m", "base")
    index_path = repo / ".git" / "index"
    os.utime(index_path, ns=(past_ns, past_ns))
    path.write_text("EDIT\n", encoding="utf-8")
    os.utime(path, ns=(past_ns, past_ns))
    assert git(repo, "diff", "HEAD", "--name-only").strip() == "base"

    without_untracked = run_cli(["--base", "main", "--worktree"], repo)
    assert without_untracked.returncode == 0, without_untracked.stderr
    assert "-BASE" in section(without_untracked.stdout, 4)
    assert "+EDIT" in section(without_untracked.stdout, 4)

    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "new_mod.py").write_text("NEW = 1\n", encoding="utf-8")
    with_untracked = run_cli(["--base", "main", "--worktree"], repo)
    assert with_untracked.returncode == 0, with_untracked.stderr
    assert "-BASE" in section(with_untracked.stdout, 4)
    assert "+EDIT" in section(with_untracked.stdout, 4)


def test_worktree_r3_literal_pathspec_filename_is_packed(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    (repo / ":(new).py").write_text("NEW = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert "- `:(new).py`" in section(result.stdout, 1)
    assert "diff --git a/:(new).py b/:(new).py" in section(result.stdout, 4)


def test_worktree_r3_sparse_checkout_outside_cone_is_packed(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, "inside/keep.py", "KEEP = 1\n", "inside base")
    commit_file(repo, "outside/base.py", "BASE = 1\n", "outside base")
    git(repo, "sparse-checkout", "init", "--cone")
    git(repo, "sparse-checkout", "set", "inside")
    (repo / "outside").mkdir(exist_ok=True)
    (repo / "outside" / "new.py").write_text("NEW = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert "- `outside/new.py`" in section(result.stdout, 1)
    assert "diff --git a/outside/new.py b/outside/new.py" in section(result.stdout, 4)


def test_worktree_r3_nested_git_repo_is_packed_as_gitlink(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    inner = repo / "inner"
    inner.mkdir()
    git(inner, "init", "-q", "-b", "main")
    commit_file(inner, "x.txt", "x\n", "inner commit")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert "- `inner`" in section(result.stdout, 1)
    sec4 = section(result.stdout, 4)
    assert "diff --git a/inner b/inner" in sec4
    assert "new file mode 160000" in sec4
    assert "Subproject commit" in sec4


def test_worktree_r3_empty_nested_repo_does_not_break_packing(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    inner = repo / "inner"
    inner.mkdir()
    git(inner, "init", "-q", "-b", "main")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    assert "- `src/app.py`" in section(result.stdout, 1)
    assert "- `inner`" not in section(result.stdout, 1)


def test_worktree_r4_head_colon_filenames_are_not_mangled(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "seed.py", "SEED = 1\n", "seed")
    (repo / "HEAD:changed.py").write_text(
        "def head_prefix_symbol():\n    return 1\n", encoding="utf-8"
    )
    (repo / "HEAD:changed.md").write_text("head_prefix_symbol mentioned\n", encoding="utf-8")
    git(repo, "--literal-pathspecs", "add", "--", "HEAD:changed.py", "HEAD:changed.md")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    impact = section(result.stdout, 5)
    assert "`head_prefix_symbol` — 0 external usages" in impact
    assert "HEAD:changed.py:" not in impact
    assert "changed.md" not in section(result.stdout, 6)


def test_worktree_r5_clean_tree_omits_working_tree_note(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "committed change")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    sec2 = section(result.stdout, 2)
    assert "committed change" in sec2
    assert "(includes working tree changes)" not in sec2


def test_worktree_permission_searchable_dir_tiers_applied(tmp_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores permission bits")
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "committed change")
    github = repo / ".github"
    os.chmod(github, 0o111)
    try:
        result = run_cli(["--base", "main", "--worktree"], repo)
    finally:
        os.chmod(github, 0o755)
    assert result.returncode == 0, result.stderr
    assert "Tier: high" in section(result.stdout, 1)


def test_worktree_permission_unreadable_tiers_fails_loudly(tmp_path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores permission bits")
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "committed change")
    tiers_path = repo / ".github" / "risk-tiers.yml"
    os.chmod(tiers_path, 0o000)
    try:
        result = run_cli(["--base", "main", "--worktree"], repo)
    finally:
        os.chmod(tiers_path, 0o644)
    assert result.returncode == 1
    assert "cannot read .github/risk-tiers.yml" in result.stderr
    assert "unclassified" not in result.stdout


@pytest.mark.parametrize(
    "extra",
    [{"GIT_GLOB_PATHSPECS": "1"}, {"GIT_ICASE_PATHSPECS": "1"}],
)
def test_worktree_r3_inherited_pathspec_env_vars(tmp_path: Path, extra: Mapping[str, str]) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    (repo / "normal.py").write_text("NEW = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo, extra=extra)
    assert result.returncode == 0, result.stderr
    assert "- `normal.py`" in section(result.stdout, 1)


def test_worktree_r4_outer_git_env_does_not_spoof_unborn_nested_head(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "app base")
    inner = repo / "inner"
    inner.mkdir()
    git(inner, "init", "-q", "-b", "main")
    (inner / "file.txt").write_text("x\n", encoding="utf-8")
    (repo / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")

    result = run_cli(
        ["--base", "main", "--worktree"],
        repo,
        extra={"GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)},
    )
    assert result.returncode == 0, result.stderr
    assert "- `src/app.py`" in section(result.stdout, 1)
    assert "- `inner`" not in section(result.stdout, 1)


def test_worktree_r5_whitespace_filename_marks_working_tree_dirty(tmp_path: Path) -> None:
    repo = repo_with_tiers(tmp_path)
    commit_file(repo, "src/app.py", "VALUE = 1\n", "committed change")
    (repo / " ").write_text("SPACE = 1\n", encoding="utf-8")

    result = run_cli(["--base", "main", "--worktree"], repo)
    assert result.returncode == 0, result.stderr
    sec2 = section(result.stdout, 2)
    assert "committed change" in sec2
    assert "(includes working tree changes)" in sec2
