# Review and merge policy

How strictly a change is reviewed and merged depends on its risk, not on who wrote it. The tier comes from the diff. An agent may raise a tier, never lower it. Start strict. Change policy gates only after reviewing recorded rework evidence, not for convenience on one PR.

## Tiers

- **Low**: docs, markdown, styles, UI assets, e2e and unit tests outside the high paths.
- **Medium**: whatever is neither high nor low, plus test/doc files inside a high path (matching both `high` and `low`). UI features, admin APIs, agent tooling, dependencies.
- **High**: the paths where a wrong change hurts most. The main data path (whatever the product takes in, processes and delivers), shared libraries, auth, OAuth and secrets, payments, the database schema, infrastructure, deploy, CI workflows, git hooks, and the tier table itself.

The table is `.github/risk-tiers.yml`; the classifier is `scripts/risk.py` in this skill. A file matching both `high` and `low` is `medium` (one reviewer checks that a test inside a high path was not weakened, without the full High gate); else `high` if it matches `high`, `low` if it matches `low`, and `medium` otherwise. The tier of a change is the highest tier among its files. An empty diff is an error, not Low.

## Merge gates

| gate | Low | Medium | High |
| --- | --- | --- | --- |
| pre-push | yes | yes | yes |
| review | none | one reviewer | one strong reviewer; a second reviewer from a different model family is opt-in (when the owner asks or a change spans several services; never a duplicate of an existing reviewer) |
| evidence in the PR | none | test output, or a screenshot | test output, a screenshot, and how to roll back |
| e2e before merge | none | none | the affected specs, run locally with the project's e2e command |
| the owner | nothing; the lead merges | autonomous merge in `execution-loop` or pre-approved runs; otherwise "ok" on the evidence | autonomous merge into `epic/*` or a non-auto-deploying branch once checks and strong review pass (owner accepts on the assembled stand before deploy); explicit "ok" on the exact commit when merging into a branch that auto-deploys to live production or when requested |
| first hour after deploy | none | none | errors and the product's failure signals (failed jobs, deliveries, queue backlogs), watched and reported after a live production deploy (does not block merge when pre-launch or no deploy occurs) |

## Rules that hold across tiers

- The initial review round uses exactly the reviewer count the table names; do not split one round into extra thematic reviewers, and never run two reviewers of the same model on the same diff.
- One review round. Re-review is capped at one round: High only, the fix diff only, the first reviewer only. There is no third or fourth control round; the lead checks pinpoint follow-ups and escalates unresolved blockers to the owner.
- High e2e runs only the affected specs; a full suite needs a shared foundation change or the owner's request.
- Independent epic subtasks land as their own compact PRs (into the default branch when safe, or into `epic/<name>` when the feature ships together), each passing the review gate for its tier. Use a single assembled epic PR with one review round only for small, indivisible epics (roughly up to 3–5K LOC total). Heavy e2e for an assembled epic runs once on the final integration PR, not per subtask.
- When an explicit owner "ok" on High is required (live auto-deploying target or owner-gated merge), it covers one commit. A new commit after that needs a new "ok".
- A change whose tier is above the risk its issue expected stops before review: the lead tells the owner, because the change probably left its scope.
- A High change goes in its own PR. Low and Medium tickets may share one.
- A hotfix into the default branch is always High.
- The release PR (release branch into the default branch) merges on green CI. A hotfix opened while a release PR is open lands as a sync PR first, then the release PR runs again.
- A slot that does not apply is recorded explicitly in the PR body rather than omitted silently. For a backend-only High change with no UI files, record `Screenshot: N/A (backend-only)` in the PR body without stopping for separate approval. When `E2E for High changes` or `First hour after a High deploy` is marked `not set up` (or the repo is pre-launch / merging without deploying), record that in the PR body and do not block merge waiting for a procedure.
- Findings of this PR close in this PR: a fix, or a reply with the reason. A finding outside the PR's scope becomes an issue only when it is high or medium with a concrete scenario. Low findings, and bugs that predate the PR, get one line in the PR description: known, not fixing.

## Recurring findings

A finding the review catches a second time moves to its source: a project rule, a lint, a test, or a trap in the brief. Record it in the project's `docs/agents/recurring-findings.md`, creating that file on the first occurrence. Review briefs read that list. This policy file stays the same across projects; findings live in the project.

## Project values

The policy text is generic; the `Workflow` section of the project's agent instructions (CLAUDE.md or AGENTS.md) supplies the concrete values.

| Workflow line | what it fills |
| --- | --- |
| Decision owner | "the owner" in the table |
| Base branch | what `--base` classifies against, and the branch a PR merges into |
| Check before push | the pre-push gate, and the test output in the evidence |
| E2E for High changes | the e2e command for the affected specs |
| First hour after a High deploy | what to watch during the first hour after a live production deploy |
| Auto-deploy to live prod | optional (`yes` / `no`, default `no`); when `yes`, merging a High PR into the base branch requires explicit owner "ok" on the exact commit |
| Reviewers | the Medium/High reviewer, an optional second reviewer from a different model family, and the strong/skeptic slot |
| `.github/risk-tiers.yml` | the tier table |

## Enforcement

The lead follows these gates. Nothing blocks a merge mechanically, and this policy assumes no branch protection. If the gates start getting skipped, the first mechanical step is a pre-push hook that refuses to push a High branch without a review marker. That hook is not part of this build.
