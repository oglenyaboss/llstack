# Execution loop

Working an issue from `ready-for-agent` to accepted. The loop is daily; the gates inside it are fixed.

## The loop

### 1. Pick from the frontier

List what is ready and unblocked, with no open blocker and no assignee. Query in [dependencies-and-frontier.md](dependencies-and-frontier.md).

Order by the repo's priority labels, then by age. Do not start with whatever is loudest in a chat.

### 2. Re-check the facts — Repair the representation, preserve the promise

For a `ready-for-agent` issue, verify that it carries a recorded, resolvable `BASE_SHA` (`git rev-parse --verify <BASE_SHA>^{commit}` succeeds) before using the diff shortcut:

- `BASE_SHA` is recorded and resolvable, and either `HEAD == BASE_SHA` or `git diff --name-only <BASE_SHA>..HEAD -- <paths from Scope and Context>` exits 0 with empty output: facts still hold — skip recon scouts and carry the issue's brief sections (`Goal` through `Check`) directly into the worker brief.
- `BASE_SHA` is recorded and resolvable, and the diff touches paths named in `Scope` or `Context`: re-check only the affected facts at the current base commit (read the diff directly for 1–2 files, or run a `Depth: quick` scout).
- `BASE_SHA` is missing or unresolvable (or the diff command fails): do not treat empty output as untouched; re-check the issue's facts against the current base commit (read directly for 1–2 files, or run a `Depth: quick` scout).
  - All facts still hold: carry the brief sections into the worker brief (adjusting `Context`, `Scope`, or `Check` only if base moved or the issue splits into sequential briefs).
  - A representation fact fails and the promise is unchanged: repair the technical representation freely — rewrite the affected `Context`/`Scope`/`Check` or choose an equivalent approach — and record `old → new` in a comment, then continue. Tactical drift is the Lead's to judge: there is no rigid file-count cap. Hold the promise intact: keep every check at full strength, keep live surfaces live (synthetic mocks stay out), and keep `Locked decisions`, non-goals, methodology, and live `Acceptance` as written.
  - Reality breaks the promise, or the fix needs an unrecorded owner choice: comment with the question, set `needs-info`, next issue.

The boundary is the promise, not the wording: change the representation freely, bring promise breaks to the owner.

### 3. Assemble a batch

A batch is every ready issue outside an epic, carried by one PR.

- When the repo has a batching script, run it: its output is the plan. Show it to the decision owner, who approves or trims the batch. Do not cut batches by hand.
- One PR per batch, one commit per issue. The commit message names the issue number.
- No size limit. The owner trims the batch when its hot spots will not fit one reading.
- The batch's risk tier is the highest tier among its issues. The gate for that tier runs once, for the whole batch.
- Independent epic subtasks land as their own compact PRs — into the default branch when safe, or into `epic/<name>` when the feature ships together — each passing the review gate for its tier. After a subtask PR merges into `epic/<name>`, record what landed on its sub-issue and close the sub-issue so dependent intra-epic subtasks unblock in the frontier, keeping the parent epic open for final integration and owner acceptance (reopen or file a `rework` follow-up if final acceptance finds a defect).
- Use a single assembled epic branch with one review round only for small, indivisible epics (roughly up to 3–5K LOC total): all child commits → one review round → fixes → at most one High re-review of the fix diff → one e2e run for High (when set up) → merge into a known non-auto-deploying target (or owner's commit approval when merging into a live auto-deploying branch), with stand verification and owner acceptance before deploy. There is no third or fourth review round.
- "A High change goes in its own PR" forbids mixing unrelated Low/Medium batch tickets into a High PR; it does not require splitting a cohesive High feature or small epic (≤3–5K LOC) into serial High PRs. One assembled branch/PR, one review round (plus at most one High re-review of the fix diff), one full gate, and one stand verification at the end.
- On a small assembled epic branch, the worker's `Check` plus the lead's diff review accepts each intermediate subtask; heavy e2e for an epic runs once on the final integration PR, not per subtask.
- Order for a batch: all commits → review → fixes → affected e2e (when set up) → merge (or owner's commit approval when merging into a branch that auto-deploys to live production). When an explicit commit approval is required, nothing changes after it.
- Review goes commit by commit: each commit against its issue, then the seams between commits in the whole diff.
- An issue that fails review leaves the batch: revert its commit or rebuild the branch without it, and apply `rework`. The rest go on.

- Parallel waves are the default: for 2–3 disjoint `ready-for-agent` issues or 2–3 disjoint non-trivial slices of one issue with a fixed contract and non-overlapping `Scope`, run each in an `hd wt` worktree with pipelined review and `hd wait --any`: see [parallel-waves.md](parallel-waves.md). Parallel worktrees govern execution, not PR shape: commits from an approved batch are integrated onto the shared batch branch for one gate and one batch PR; commits from a multi-slice issue are integrated onto the issue branch for one gate and one PR; small assembled epic commits go to `epic/<name>` for one review round and one PR; independent unbatched issues and large epics (>3–5K LOC) land via pipelined individual PRs. Keep single tightly-coupled modules and trivial `xs` edits in one worker; never split by file count into serial workers. Independent PRs and worktrees with disjoint `Scope` run freely in parallel with no artificial cap on open PRs — only overlapping files or dependent commits serialize.

Claim each issue with an assignee before starting. Release the claim if you stop.

### 4. Implement and check

A worker's `Check:` is a fast targeted package/test/lint command (10–30 s) plus `Red:` on the new acceptance test; the heavy repo-wide full-suite, integration, and build gates run once before the PR, not inside every intermediate worker's `Check:`: standalone installs run the configured command directly or through their executor, and Herdr users run it through `sk`. Before submitting a worker brief, confirm every file authorized for edits in `Decisions`/`Requirements` is explicitly listed in `Scope:`. On strict-lint UI files, batch edits per logical block before running lint/typecheck. When the worker's `Check` and `red` gate already cover the issue's acceptance cases, do not spawn an extra standalone verifier agent to re-run the same suite. For migrations or ports, require a 1-to-1 mapping of legacy cases to new tests before accepting `done`; when a change crosses a stateful seam between issues, include at least one negative or cross-boundary runtime integration test. For epics or High features coupled to an external media stream, third-party format, or physical device, require at least one end-to-end check against a real captured artifact/stream or live device (not synthetic fixtures alone) plus a safe diagnostic reason code on failure instead of a generic `failed`. The review policy decides what evidence the PR needs beyond that: test output, a screenshot, rollback instructions, a local e2e of the affected flow.

A UI screenshot is evidence for a UI change. Before showing a UI change to the owner, compare the rendered result against the approved mockup or prototype (or target screens) and run a short 2–3 item visual/interaction check (layout and overflow, empty/error/loading states, primary user path). For multi-screen or shared-shell UI, test live navigation transitions (the shared layout/chrome preserves DOM node identity without remounting) and focus movement after validation failure. For a backend-only change with no UI files, record `Screenshot: N/A (backend-only)` in the PR body without stopping for separate approval.

### 5. Open the PR

- Title names the outcome, not the file.
- Body carries: what changed, the risk tier and the paths that set it, the evidence the policy asks for, the issues it touches, and a rollback line for high risk.
- Link issues with `Refs #N`. Use `Closes #N` only when the Workflow section records auto-close on merge as a deliberate choice.
- Keep one review round. On high risk, fixes get a second review of the fix diff, by one reviewer. That re-review is the last: the lead checks pinpoint follow-ups and escalates unresolved blockers to the owner. When an explicit owner commit approval is required (live auto-deploy target or owner-gated merge), new commits after that approval need a new approval.

### 6. Pass the gate and verify the stand

The gate depends on the risk tier and is defined in the `pr-risk` skill, `skills/pr-risk/references/review-policy.md`. This skill does not restate it.

If the diff's tier is above the expected tier from the issue, stop before review and say so. A jump in tier usually means the change drifted outside its scope.

Never lower a tier to pass a gate. Raise it and take the slower path.

After review fixes land on the final assembled revision — for a UI feature, a High change without automated e2e, or the final assembled epic/batch — verify once:

- **Epic with a terminal Acceptance / Holdout child (>2 implementation children):** run the terminal `Acceptance / Holdout` child once on the assembled post-review-fix build, executed by a fresh observe-only `sidekick` (no fixes, no snapshot updates; the author never certifies its own change). It fills the `## Acceptance Pack` table (`Scenario | Build SHA & surface | Expected vs actual | Status | Evidence`) in the epic container (or the closing comment) — one row per scenario from the Epic Contract's live holdout scenarios — so screenshots, captures, and measurements stay scannable in one table. Reserved holdout inputs are delivered directly to the fresh observe-only `sidekick` at verification time, not published in the shared parent or leaf issues. Fix findings in 1-2 bounded worker fix rounds, re-run the affected scenarios observe-only, and escalate residual failures to the owner. This replaces duplicate ad-hoc stand verification per leaf or subtask.
- **Smaller epics (≤2 implementation children), non-epic UI, High, or batch:** run one sidekick stand verification against the live local or preview stand (browser or real API requests covering the spec's `Acceptance` flow with screenshots/output), then hand that verified stand and a short report to the owner for final acceptance and deploy confirmation.

Skip stand smoke-checks on routine backend subtasks when `check`, integration tests, and review already pass.

When hosted CI (e.g. GitHub Actions) is blocked by an account billing or quota limit on a target branch without branch protection or live auto-deploy (excluding release PRs, which remain gated by `skills/pr-risk/references/review-policy.md`), run the exact CI equivalent locally on the final commit SHA, record the billing block and local results in the PR, and continue under the autonomous merge contract instead of stalling on billing (escalate only when no local equivalent exists).

### 7. Deploy and watch

A merge is not a deploy. After the deploy, high-risk changes get the first-hour watch named in the Workflow section: errors, failed deliveries, queue depth, whatever that command checks, plus rollback instructions ready.

### 8. Record acceptance

The decision owner checks the behavior where they use it and comments with what they checked. That comment is the acceptance record.

- No issue closes before this, by default.
- Epic closure follows the contract's **Rollout & acceptance mode**: by default the evidence is delivered and the owner accepts. When the contract delegates objective closure on a complete Acceptance Pack, the lead closes only when every mandatory scenario row is `pass`. Any `fail` or `blocked` row keeps the epic open and escalates to the owner for an explicit decision (fix, waive, or re-plan) — never close on a pack with a `fail` or `blocked` row.
- When the decision owner explicitly delegated autonomous execution and acceptance for the run or batch, the lead posts the acceptance comment with the concrete verification evidence (commands, stand checks, exact SHA) and closes the issue right after merge; reopen or file a `rework` follow-up if the owner later spots a defect.
- When closing an epic or handing off a user-facing build, include a concise 3–5 bullet product changelog stating what the user will actually see/use now and what was intentionally deferred to a follow-up epic.
- If the repo enabled auto-close on merge, the issue closes early. Record acceptance anyway, and treat an acceptance that never arrives as an open question, not as done.
- When acceptance finds a defect, apply `rework`, reopen or file a follow-up, and run the rework pass.

## The completion ladder

Four claims, four kinds of evidence. Report which one you reached.

| Stage | Evidence | What it is not |
|---|---|---|
| Worker done | `check` exit 0, scope clean, diff read line by line | Accepted |
| Merged | Gate passed, merge commit on the base branch | Deployed |
| Deployed | Deploy record, first-hour watch for high risk | Accepted |
| Accepted | The decision owner's comment naming what was checked | Permanent; a later defect reopens it |

Statements like "shipped", "finished", or "done" need a stage attached. A merged PR reported as done is the most common way a process loses track of what is actually live.

## After the cycle

Count three things: issues closed, time from claim to acceptance, and the share of closed issues carrying `rework`. Compare them with what was committed at the start of the cycle. If `rework` is growing, find the layer that should have caught the rework and fix it there. The per-item pass lives in the main skill, step 6.

## Estimates in the loop

The size on the issue is human attention, not machine time. It tells you how many issues fit in a cycle, not how long a model takes to type. See [estimation.md](estimation.md).
