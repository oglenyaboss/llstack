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

from risk import (  # noqa: E402
    changed_files,
    classify,
    glob_to_regex,
    load_tiers,
    parse_filters_yaml,
)

SCRIPT = SCRIPTS_DIR / "risk.py"

FIXTURE = """\
high:
  - "apps/shared/**"
  - "apps/webhook/**"
  - "src/tools/propose-live-change*"
low:
  - "docs/**"
  - "**/*.md"
  - "apps/ui/public/**"
  - "**/*.spec.ts"
"""

TIERS = load_tiers(FIXTURE)

PATH_TABLE = 'high:\n  - "src/auth/**"\nlow:\n  - "**/*.md"\n'

GIT_ENV: dict[str, str] = {
    **os.environ,
    "GIT_AUTHOR_NAME": "risk test",
    "GIT_AUTHOR_EMAIL": "risk@example.com",
    "GIT_COMMITTER_NAME": "risk test",
    "GIT_COMMITTER_EMAIL": "risk@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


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


def write_working_file(repo: Path, name: str, content: str = "x\n") -> None:
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    git(repo, "add", "-N", "--", name)


def path_tiers() -> dict[str, list[re.Pattern[str]]]:
    return load_tiers(PATH_TABLE)


def repo_with_branch_diff(tmp_path: Path) -> Path:
    repo = temp_repo(tmp_path)
    commit_file(repo, "a.txt", "a\n", "a")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "b.txt", "b\n", "b")
    return repo


def repo_with_custom_table(tmp_path: Path) -> Path:
    repo = temp_repo(tmp_path)
    commit_file(repo, "core/x.txt", "x\n", "x")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "core/y.txt", "y\n", "y")
    (repo / "config").mkdir()
    (repo / "config" / "tiers.yml").write_text(
        'high:\n  - "core/**"\nlow:\n  - "docs/**"\n', encoding="utf-8"
    )
    return repo


def repo_with_two_commit_diff(tmp_path: Path) -> Path:
    repo = temp_repo(tmp_path)
    commit_file(repo, "core/x.txt", "x\n", "x")
    git(repo, "checkout", "-q", "-b", "f")
    commit_file(repo, "core/y.txt", "y\n", "y")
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


def test_a1_ui_public_assets_and_docs_are_low() -> None:
    assert classify(["apps/ui/public/x.svg", "docs/a.md"], TIERS).tier == "low"


def test_a2_ui_logic_outside_the_lists_is_medium() -> None:
    result = classify(["apps/ui/src/Page.tsx"], TIERS)
    assert result.tier == "medium"
    assert result.files["medium"] == ["apps/ui/src/Page.tsx"]


def test_a3_one_high_file_raises_the_whole_pr_to_high() -> None:
    result = classify(["apps/ui/src/a.tsx", "apps/shared/k.ts"], TIERS)
    assert result.tier == "high"
    assert result.files["high"] == ["apps/shared/k.ts"]


def test_a4_a_spec_inside_the_high_zone_is_medium() -> None:
    result = classify(["apps/webhook/src/a.spec.ts"], TIERS)
    assert result.tier == "medium"
    assert result.files["medium"] == ["apps/webhook/src/a.spec.ts"]


def test_a4b_a_spec_plus_prod_code_in_the_high_zone_stays_high() -> None:
    result = classify(["apps/webhook/src/a.spec.ts", "apps/webhook/src/a.ts"], TIERS)
    assert result.tier == "high"
    assert result.files["high"] == ["apps/webhook/src/a.ts"]
    assert result.files["medium"] == ["apps/webhook/src/a.spec.ts"]


def test_a5_a_spec_outside_the_high_zone_is_low() -> None:
    assert classify(["apps/admin/members.spec.ts"], TIERS).tier == "low"


def test_a6_live_change_tools_are_high() -> None:
    assert classify(["src/tools/propose-live-change.tool.ts"], TIERS).tier == "high"


def test_a7_double_star_md_matches_a_root_file() -> None:
    assert classify(["README.md"], TIERS).tier == "low"


def test_a8_empty_diff_is_an_error_not_low() -> None:
    with pytest.raises(ValueError, match="empty diff: nothing to classify"):
        classify([], TIERS)


def test_a9_a_tier_outside_high_low_is_an_error() -> None:
    with pytest.raises(ValueError, match='tier "medium" is not supported'):
        load_tiers('medium:\n  - "apps/**"\n')


def test_a10_duplicate_tier_key() -> None:
    with pytest.raises(ValueError) as error:
        parse_filters_yaml("high:\n  - a\nhigh:\n  - b\n", "t.yml")
    assert str(error.value) == "t.yml: duplicate tier high"


def test_a11_list_item_outside_a_tier() -> None:
    with pytest.raises(ValueError) as error:
        parse_filters_yaml("  - a\n", "t.yml")
    assert str(error.value) == "t.yml: list item outside a tier: - a"


def test_a12_star_does_not_cross_a_slash() -> None:
    assert glob_to_regex("apps/*.ts").fullmatch("apps/x/y.ts") is None
    assert glob_to_regex("apps/*.ts").fullmatch("apps/a.ts") is not None


def test_a13_changed_files_compares_merge_base_with_the_working_tree(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    (repo / "a.txt").write_text("a modified\n", encoding="utf-8")
    assert changed_files("main", repo) == ["a.txt", "b.txt"]


def test_a14_the_cli_roots_the_default_table_at_the_project(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").write_text(FIXTURE, encoding="utf-8")
    nested = repo / "nested"
    nested.mkdir()
    result = run_cli(["--base", "main"], nested)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[0] == "medium"


def test_a15_the_cli_runs_through_a_symlinked_skill_directory(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").write_text(FIXTURE, encoding="utf-8")
    link = tmp_path / "link" / "pr-risk"
    link.parent.mkdir()
    link.symlink_to(SCRIPT.parent.parent)
    result = subprocess.run(
        [sys.executable, str(link / "scripts" / "risk.py"), "--base", "main"],
        cwd=repo,
        capture_output=True,
        encoding="utf-8",
        env=GIT_ENV,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[0] == "medium"


def test_b1_config_takes_another_table_rooted_at_the_project(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    nested = repo / "nested"
    nested.mkdir()
    result = run_cli(["--base", "main", "--config", "config/tiers.yml"], nested)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "high\nhigh: core/y.txt\n"


def test_b2_config_accepts_an_absolute_path(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    table = repo / "config" / "tiers.yml"
    result = run_cli(["--base", "main", f"--config={table}"], repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[0] == "high"


def test_b3_a_missing_config_file_is_an_error_naming_the_path(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    result = run_cli(["--base", "main", "--config", "config/missing.yml"], repo)
    assert result.returncode == 1
    assert "risk.py: " in result.stderr
    assert "config/missing.yml" in result.stderr
    assert result.stdout == ""


def test_b4_an_unknown_argument_is_a_usage_error_not_a_silent_default(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    result = run_cli(["--bse", "main"], repo)
    assert result.returncode == 2
    assert "usage" in result.stderr
    assert result.stdout == ""


def test_b5_base_with_no_value_is_a_usage_error(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    result = run_cli(["--base"], repo)
    assert result.returncode == 2
    assert "usage" in result.stderr


def test_b6_a_base_that_does_not_resolve_names_the_base(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").write_text(FIXTURE, encoding="utf-8")
    result = run_cli(["--base", "nope"], repo)
    assert result.returncode == 1
    assert "cannot classify against base nope" in result.stderr
    assert result.stdout == ""


def test_b7_help_prints_usage_and_exits_zero(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    result = run_cli(["--help"], repo)
    assert result.returncode == 0
    assert result.stdout.startswith("usage: python3 risk.py [--base <ref>] [--config <path>]")
    assert "--base <ref>" in result.stdout
    assert "--config <path>" in result.stdout


def test_b8_a_malformed_table_names_the_table_it_read(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    (repo / "config" / "broken.yml").write_text("core:\n  - a\n", encoding="utf-8")
    result = run_cli(["--base", "main", "--config", "config/broken.yml"], repo)
    assert result.returncode == 1
    assert "config/broken.yml" in result.stderr


def test_c1_an_empty_flow_list_is_an_empty_tier() -> None:
    assert parse_filters_yaml('high:\n  - "src/**"\nlow: []\n', "t.yml") == {
        "high": ["src/**"],
        "low": [],
    }
    assert parse_filters_yaml("high:\n  - src/**\nlow: [ ]\n", "t.yml") == {
        "high": ["src/**"],
        "low": [],
    }
    assert parse_filters_yaml('high:\n  - "src/**"\nlow: [] # no low paths\n', "t.yml") == {
        "high": ["src/**"],
        "low": [],
    }
    table = load_tiers('high:\n  - "src/**"\nlow: []\n')
    assert classify(["src/a.ts"], table).tier == "high"
    assert classify(["docs/a.md"], table).tier == "medium"


def test_c2_a_non_empty_flow_list_is_unsupported() -> None:
    with pytest.raises(ValueError, match=r"t\.yml: unsupported line \(fail-closed\)"):
        parse_filters_yaml('low: ["docs/**"]\n', "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: unsupported line \(fail-closed\)"):
        parse_filters_yaml("low: [docs/**]\n", "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: unsupported line \(fail-closed\)"):
        parse_filters_yaml('low: ["a", "b"]\n', "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: .*fail-closed"):
        parse_filters_yaml('high:\n  - "src/**"\n  - [a]\n', "t.yml")


def test_c3_json_escapes_decode_to_their_characters() -> None:
    text = 'high:\n  - "src/\\u0444\\u0430\\u0439\\u043b/**"\n  - "src/\\ud83d\\ude00/**"\n'
    assert parse_filters_yaml(text, "t.yml") == {"high": ["src/файл/**", "src/😀/**"]}


def test_c4_hash_inside_a_quoted_glob_is_content_not_a_comment() -> None:
    table = load_tiers('high:\n  - "src/a #b/**"\nlow:\n  - "docs/**" # trailing comment\n')
    assert classify(["src/a #b/x.ts"], table).tier == "high"
    assert classify(["docs/a.md"], table).tier == "low"
    assert classify(["src/a/x.ts"], table).tier == "medium"


def test_c5_an_unquoted_hash_comments_only_after_whitespace() -> None:
    assert parse_filters_yaml("high:\n  - src/a#b/**\n", "t.yml") == {"high": ["src/a#b/**"]}
    assert parse_filters_yaml("high:\n  - src/a/** # note\n", "t.yml") == {"high": ["src/a/**"]}


def test_c6_a_single_quoted_glob_keeps_a_doubled_apostrophe() -> None:
    assert parse_filters_yaml("high:\n  - 'src/it''s/**'\n", "t.yml") == {"high": ["src/it's/**"]}
    assert parse_filters_yaml("high:\n  - 'src/a #b/**'\n", "t.yml") == {"high": ["src/a #b/**"]}


def test_c7_malformed_or_ambiguous_quoted_patterns_fail_closed() -> None:
    with pytest.raises(ValueError, match=r"t\.yml: .*fail-closed"):
        parse_filters_yaml('high:\n  - "src/\\q/**"\n', "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: .*unterminated"):
        parse_filters_yaml('high:\n  - "src/oops/**\n', "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: .*unterminated"):
        parse_filters_yaml("high:\n  - 'src/oops/**\n", "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: .*fail-closed"):
        parse_filters_yaml('high:\n  - "a" "b"\n', "t.yml")
    with pytest.raises(ValueError, match=r"t\.yml: .*fail-closed"):
        parse_filters_yaml("high:\n  - 'a' junk\n", "t.yml")


def test_d1_changed_files_keeps_unicode_and_inner_spaces(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    name = "src/auth/файл с пробелом.ts"
    write_working_file(repo, name)
    files = changed_files("main", repo)
    assert name in files
    assert classify(files, path_tiers()).tier == "high"


def test_d2_changed_files_keeps_a_newline_in_a_filename(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    name = "src/auth/line\nbreak.ts"
    write_working_file(repo, name)
    files = changed_files("main", repo)
    assert name in files
    assert classify(files, path_tiers()).tier == "high"


def test_d3_changed_files_does_not_trim_edge_spaces_from_a_filename(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    name = " src/auth/edge .md "
    write_working_file(repo, name)
    files = changed_files("main", repo)
    assert name in files
    assert name.strip() not in files
    table = load_tiers('high:\n  - " src/auth/edge .md "\n')
    assert classify(files, table).tier == "high"


def test_d4_the_cli_reports_high_for_a_unicode_newline_path(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").write_text(PATH_TABLE, encoding="utf-8")
    write_working_file(repo, "src/auth/строка\nпереноса.ts")
    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[0] == "high"


def test_d5_changed_files_keeps_a_carriage_return_in_a_filename(tmp_path: Path) -> None:
    repo = repo_with_branch_diff(tmp_path)
    name = "src/auth/line\rbreak.ts"
    write_working_file(repo, name)
    files = changed_files("main", repo)
    assert name in files
    assert classify(files, path_tiers()).tier == "high"


def test_glob_question_mark_matches_one_unicode_scalar() -> None:
    table = load_tiers('high:\n  - "auth/?.ts"\n')
    assert classify(["auth/😀.ts"], table).tier == "high"


def test_glob_two_question_marks_need_two_unicode_scalars() -> None:
    table = load_tiers('high:\n  - "auth/??.ts"\n')
    assert classify(["auth/😀.ts"], table).tier == "medium"


def test_glob_dotall_matches_a_newline_inside_a_path() -> None:
    table = load_tiers('high:\n  - "core/**"\n')
    assert classify(["core/a\nb.txt"], table).tier == "high"


def test_glob_fullmatch_rejects_a_trailing_newline() -> None:
    table = load_tiers('high:\n  - "core/x.txt"\n')
    assert classify(["core/x.txt\n"], table).tier == "medium"


def test_cli_unknown_argument_names_the_argument(tmp_path: Path) -> None:
    repo = repo_with_custom_table(tmp_path)
    result = run_cli(["--bogus"], repo)
    assert result.returncode == 2
    lines = result.stderr.splitlines()
    assert lines[0] == 'risk.py: unknown argument "--bogus"'
    assert any(line.startswith("usage: python3 risk.py") for line in lines)
    assert result.stdout == ""


def test_cli_empty_diff_exits_one(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(repo, ".github/risk-tiers.yml", 'high:\n  - "core/**"\n', "table")
    result = run_cli(["--base", "HEAD"], repo)
    assert result.returncode == 1
    assert result.stderr == "risk.py: empty diff: nothing to classify\n"
    assert result.stdout == ""


def test_cli_default_table_classifies_high(tmp_path: Path) -> None:
    repo = repo_with_two_commit_diff(tmp_path)
    (repo / ".github").mkdir()
    (repo / ".github" / "risk-tiers.yml").write_text("high:\n  - core/**\n", encoding="utf-8")
    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout == "high\nhigh: core/y.txt\n"


def test_r5_clean_rename_from_high_to_low_is_classified_high(tmp_path: Path) -> None:
    repo = temp_repo(tmp_path)
    commit_file(
        repo,
        ".github/risk-tiers.yml",
        'high:\n  - "src/**"\nlow:\n  - "docs/**"\n',
        "tiers",
    )
    commit_file(repo, "src/high.py", "VALUE = 1\n", "high source")
    git(repo, "checkout", "-q", "-b", "f")
    (repo / "docs").mkdir()
    git(repo, "mv", "src/high.py", "docs/low.py")
    git(repo, "commit", "-q", "-m", "rename to docs")

    result = run_cli(["--base", "main"], repo)
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[0] == "high"
    assert "high: src/high.py" in result.stdout
