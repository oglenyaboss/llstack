# Review and merge policy

How strictly a change is reviewed and merged depends on its risk, not on who wrote it. The tier comes from the diff. An agent may raise a tier, never lower it. Start strict. Change policy gates only after reviewing recorded rework evidence, not for convenience on one PR.

## Tiers

- **Low**: docs, markdown, styles, UI assets, e2e and unit tests outside the high paths.
- **Medium**: whatever is neither high nor low, plus test/doc files inside a high path (matching both `high` and `low`). UI features, admin APIs, agent tooling, dependencies.
- **High**: the paths where a wrong change hurts most. The main data path (whatever the product takes in, processes and delivers), shared libraries, auth, OAuth and secrets, payments, the database schema, infrastructure, deploy, CI workflows, git hooks, and the tier table itself.

The table is `.github/risk-tiers.yml`; the classifier is `scripts/risk.py` in this skill. A file matching both `high` and `low` is `medium` (one reviewer checks that a test inside a high path was not weakened, without the full High gate); else `high` if it matches `high`, `low` if it matches `low`, and `medium` otherwise. The tier of a change is the highest tier among its files. An empty diff is an error, not Low.

## Merge gates

**Live production boundary (applies to every tier and to release PRs):** merging into a branch that auto-deploys to live production always requires explicit owner confirmation on the exact commit and an established first-hour monitoring procedure for High changes. If the PR's actual target branch is not covered by `Auto-deploy to live prod` in `Workflow`, do not assume `no` — verify the repo's deploy/CI config once or ask the owner and record `yes` or `no` in `Workflow` before allowing autonomous merge.

| gate | Low | Medium | High |
| --- | --- | --- | --- |
| pre-push | yes | yes | yes |
| review | none | one reviewer | one strong reviewer; a second reviewer from a different model family is opt-in (when the owner asks or a change spans several services; never a duplicate of an existing reviewer) |
| evidence in the PR | none | test output, or a screenshot | test output, a screenshot, and how to roll back |
| e2e before merge | none | none | the affected specs, run locally with the project's e2e command (when `E2E for High changes` is `not set up`, record that in the PR and run one stand verification against the live local/preview stand after review fixes before owner acceptance) |
| the owner | nothing; the lead merges — unless the target auto-deploys to live production, which needs explicit owner confirmation on the exact commit | the lead merges into a known non-auto-deploying branch once gate checks pass; explicit owner "ok" on the exact commit when the target auto-deploys to live production or when the owner requests it | the lead merges into a known non-auto-deploying branch once checks and strong review pass (owner accepts on the verified stand before deploy); explicit "ok" on the exact commit when merging into a live auto-deploying branch or when requested |
| first hour after deploy | none | none | errors and the product's failure signals (failed jobs, deliveries, queue backlogs), watched and reported after a live production deploy (deferred when merging without a live deploy) |

## Rules that hold across tiers

- The initial review round uses exactly the reviewer count the table names; do not split one round into extra thematic reviewers, and never run two reviewers of the same model on the same diff.
- One review round. Medium-risk changes never get a second reviewer round: the lead verifies fix diffs directly. Re-review is capped at one round: High only, the fix diff only, the first reviewer only. There is no third or fourth control round; the lead checks pinpoint follow-ups and escalates unresolved blockers to the owner.
- Generating and passing `review-pack.md` via `review_pack.py` is the default first step before launching any reviewer, so reviewers do not blow up context/compaction.
- Heavy `sk` gates (repo-wide full suites, e2e, integration, and builds) run once after review fixes before the PR, not before every review round.
- High e2e runs only the affected specs; a full suite needs a shared foundation change or the owner's request.
- Independent epic subtasks land as their own compact PRs (into the default branch when safe, or into `epic/<name>` when the feature ships together), each passing the review gate for its tier. Use a single assembled epic PR with one review round only for small, indivisible epics (roughly up to 3–5K LOC total). Heavy e2e for an assembled epic runs once on the final integration PR, not per subtask.
- When an explicit owner "ok" on High is required (live auto-deploying target or owner-gated merge), it covers one commit. A new commit after that needs a new "ok".
- A change whose tier is above the risk its issue expected stops before review: the lead tells the owner, because the change probably left its scope.
- A High change goes in its own PR: this forbids mixing unrelated Low/Medium batch tickets into a High PR, not splitting a cohesive High feature or small epic (≤3–5K LOC) into serial High PRs. A cohesive feature or small epic ships on one assembled branch/PR with one review round (plus at most one High re-review of the fix diff), one full gate, and one stand verification at the end. Low and Medium tickets may share one PR.
- A hotfix into the default branch is always High.
- The release PR (release branch into the default branch) merges on green CI unless the target branch auto-deploys to live production, which still requires explicit owner confirmation. A hotfix opened while a release PR is open lands as a sync PR first, then the release PR runs again.
- A slot that does not apply is recorded explicitly in the PR body rather than omitted silently. For a backend-only High change with no UI files, record `Screenshot: N/A (backend-only)` in the PR body without stopping for separate approval. When `E2E for High changes` is `not set up`, record that in the PR body and use a targeted stand verification after review fixes instead of blocking merge for a new command. When `First hour after a High deploy` is `not set up`, defer it only for merges that do not deploy to live production; an actual live deploy (including merging into a live auto-deploying branch) still requires establishing what to watch first.
- Findings of this PR close in this PR: a fix, or a reply with the reason. A finding outside the PR's scope becomes an issue only when it is high or medium with a concrete scenario. Low findings, and bugs that predate the PR, get one line in the PR description: known, not fixing.
- Merge closes regular issues and epic sub-issues by default: `Closes #N` auto-closes only when the PR targets the repository's default branch, while PRs targeting any non-default branch (including `epic/<name>`) must close each landed issue manually immediately after merge with a comment stating what landed and what verified it. The parent epic stays open until all waves are integrated and final acceptance completes. Closing on merge is tracker hygiene, not acceptance or deploy evidence; a post-merge defect reopens the issue or files a `rework` follow-up.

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
| Auto-deploy to live prod | `yes` or `no` for the base branch (and any other deploying branches); if the PR's actual target branch is not covered, verify deploy/CI config once or ask the owner before allowing autonomous merge |
| Reviewers | names `review-a` (the default reviewer slot) and, for High, `strong: <slot>` (the strong reviewer). `strong: <slot>` must name an accounted strong reviewer slot (e.g., `review-a`, never `skeptic`): `skeptic` is an optional on-demand add-on excluded from the review ledger/cap in `hd` and never replaces mandatory review. An optional second reviewer must be from a different model family than every reviewer already on the diff |
| Risk table (`.github/risk-tiers.yml`) | the tier table |

## Enforcement

The lead follows these gates. Nothing blocks a merge mechanically, and this policy assumes no branch protection. If the gates start getting skipped, the first mechanical step is a pre-push hook that refuses to push a High branch without a review marker. That hook is not part of this build.
