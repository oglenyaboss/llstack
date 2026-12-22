---
name: pr-risk
description: "Review depth and merge gates from a change's risk tier: Low, Medium or High. Use when reviewing, merging, or setting up PR risk tiers and review policy."
---

# PR risk

Review depth and merge gates follow the risk of the change. Compute the tier from the diff before review and again before merge. [references/review-policy.md](references/review-policy.md) holds the gates; this file covers the classifier and how to run the review.

## Project values

Read the `Workflow` section of the project's agent instructions (CLAUDE.md or AGENTS.md): decision owner, base branch, check, e2e and post-deploy commands, reviewer models. These values bind the policy to the project; they never weaken a gate. When a value you need is missing, ask the owner and record the answer in that section. A command you have not seen run in the repo or its CI is not a value.

Without that section, the base is `origin/HEAD` and the owner is the user you are working for.

## Classify

From the project:

```sh
python3 <this skill's directory>/scripts/risk.py --base <base branch>
```

The first line is `low`, `medium` or `high`. High and Medium file groups follow when present; Low currently has only the tier line. Exit 0 means classified, 1 means it could not classify, 2 is a usage error. A nonzero exit is never Low.

```sh
python3 .../scripts/risk.py --base origin/main                      # default table: .github/risk-tiers.yml
python3 .../scripts/risk.py --base origin/main --config ci/tiers.yml # another table, rooted at the project
```

A relative `--config` is read from the project root. Unknown arguments fail rather than silently selecting the default base.

## Review

Medium gets one reviewer and never gets a second reviewer round (the lead verifies fix diffs directly; re-review is High only). High gets one strong reviewer by default; a second reviewer from a different model family is opt-in when the owner asks or a change spans several services (never duplicating an existing reviewer's family). The second family pays off only when that model is strong: a weak model from another family adds latency without catching defects a strong reviewer missed. Generating and passing a budgeted review pack via `review_pack.py` is the default first step before launching any reviewer, so reviewers do not blow up context/compaction:

```sh
python3 <this skill's directory>/scripts/review_pack.py --base <base branch> --out /tmp/<run>/review-pack.md [--spec <path>]
python3 <this skill's directory>/scripts/review_pack.py --base <base branch> --worktree --out /tmp/<run>/review-pack.md # pre-commit
```

The pack bundles six fixed sections from the committed `<base>...HEAD` snapshot under hard line caps (risk & changed files, commits, recurring findings & spec, risk-ordered diff with `.diff.patch` spill over `--max-diff-lines`, external `git grep` impact map, and `*.md` doc-drift candidates) without generic repo docs or full source dumps. Add `--worktree` before commits exist to pack staged, unstaged and non-ignored untracked changes against the merge base without mutating the real git index; omit it to keep the committed snapshot. When a verified `sk` test/build run already covers the change, name its output path in the review brief (`Verification already run:`) so reviewers reuse it instead of re-running full suites that already passed. Heavy `sk` gates (repo-wide full suites, e2e, integration, and builds) run once after review fixes before the PR, not before every review round. Give each reviewer [references/review-brief.md](references/review-brief.md), filled in with the pack path, and run it with whatever your client offers: a subagent, another agent CLI, or `herdr-delegate` reviewers (`hd spawn <name> reviewer`). Open 1–3 cited `file:line` per reviewer before trusting its findings, then merge them into one row per root cause: finding, severity, who found it, verified.

## Act on the tier

- You may raise the tier, never lower it. Policy changes require explicit approval based on recorded rework evidence, not an exception for an inconvenient PR.
- A tier above the issue's expected risk stops work before review. Tell the owner; the change may have left its scope.
- Follow the policy's gate table and rules for review rounds, evidence, PR separation, hotfixes, release PRs, findings, and merge approval — including its handling of `E2E for High changes` and `First hour after a High deploy` when either is `not set up`. Those rules live only in [references/review-policy.md](references/review-policy.md); this file does not restate them.
- On merge, regular issues and epic sub-issues close by default: `Closes #N` auto-closes only when the PR targets the repository's default branch, while PRs targeting any non-default branch (including `epic/<name>`) must close each landed issue manually immediately after merge with a comment stating what landed and what verified it; the parent epic stays open until waves and final acceptance complete. Details: the merge-closing rule in [references/review-policy.md](references/review-policy.md).
- Store recurring findings in the project's `docs/agents/recurring-findings.md`. Review briefs point at that file when it exists.

## Adopt it in a project

Copy [references/risk-tiers.example.yml](references/risk-tiers.example.yml) to `.github/risk-tiers.yml` and replace its paths with the project's own, agreed with the owner. Keep `.github/risk-tiers.yml` itself in High, so a change to the table cannot lower its own tier.

## Classifier limits

The script reads git and one path table. It writes no files and makes no network or model calls.

- Globs: `**` crosses directories, `*` stays inside one path segment, `?` is one character. Paths matching both High and Low (e.g. a test or doc inside a High path) are Medium; unmatched paths are Medium. Empty diff is an error.
- The supported YAML subset is a high/low mapping to block lists of glob strings or empty flow lists such as `low: []`. Unsupported structures, duplicate tiers and malformed quoting fail closed.
- Only tracked changes enter the diff. A new file needs `git add -N <path>` before classification.
- Requires git and Python 3.9 or newer.

This classifier and written policy do not enforce branch protection. A hand-typed tier overrides nothing. The policy's Enforcement section describes a possible future push gate, not an installed one.

## Tests

```sh
uv run pytest -n auto skills/pr-risk/tests/
```
