# Execution loop

Working an issue from `ready-for-agent` to accepted. The loop is daily; the gates inside it are fixed. A prepared epic delivered by number («Реализуй #N») enters through the section below, then follows this same loop.

## Entry by epic number: «Implement #N»

Delivery of a prepared epic starts from its parent, on an explicit owner instruction naming that epic («Реализуй #N»). A stage label on the parent (`ready-for-delivery`) records that the plan is verified; it is not the instruction, and labels never start a stage. This entry narrows step 1 below; it is not a second loop, and it changes nothing about the claim, the post-claim `BASE_SHA` re-check, parallel waves, delegation, gates, permissions, or the merge ≠ deploy ≠ acceptance distinction.

### Entry check: parent first, then only its own frontier

Before claiming anything, run the entry check:

1. Read the parent: its goal, the recorded agreements (the `D<n>` revision and the owner's verbatim decision if present, plus the Epic Contract's locked decisions), the original scenarios including the negative and false-green ones, the dependency DAG and coverage, and the rollout & acceptance mode — in particular whether objective closure is delegated. For an already-ready epic that predates `D<n>` and the stage labels, verify the agreements as recorded (locked decisions and the owner decision in the contract or body); do not demand new `D<n>` revisions or labels, and do not re-register or re-plan the product for their absence. The children still meet ordinary `ready-for-agent` readiness.
2. Candidates are the intersection of the frontier with this parent: only this epic's own sub-issues that are `ready-for-agent`, unassigned, and `blocked_by == 0` (or whose intra-epic blocker is already verified and integrated on the epic branch, per [parallel-waves.md](parallel-waves.md)). Never claim or queue the parent itself. Exclude dependent children and every foreign ready task — another epic's free child or an unrelated ready issue — however free it looks.
3. Claim and the step 2 `BASE_SHA` re-check apply only to a selected free child of this epic. The parent is never claimed.

Probe the surface acceptance needs (stand, device, credentials) as part of the entry check. No access to that stand or surface is a `blocked` row with what is missing recorded — never a reason to substitute reasoning or mocks, and never a reason to rewrite the agreed goal. No permission for a production or deploy action blocks that action: there is no deploy. Missing access or permission is a blocker, not a licence to change the agreements. Independent safe work continues.

### Decision journal: drift inside the promise, delta back to the owner

Keep a decision journal in the parent (a section or comments). Every significant in-flight decision records its author, the change, the reason, and the consequences for tasks and checks. The author is the lead or a worker — never quote an agent's decision as the owner's words.

Fix inside the promise yourself, and journal it:

- representation drift: a module moved, a path or name went stale, the base moved — repair the affected `Context`/`Scope`/`Check` references and continue (step 2);
- missed work: the plan omitted an agreed child, check, or scenario — add it back at full strength and note why it was missing;
- a reversible technical choice inside the agreed boundaries — decide it and journal the consequences.

Stop and escalate only when the fix would introduce a new product commitment, drop or weaken a promised outcome, break a recorded constraint, or need a separate permission. Then pause the dependent part only and return a single delta question to the owner: the facts that changed, the options, and your recommendation. Independent safe work continues while the question is open. After the answer, version the changed record (keep the old revision), update only the affected children, coverage, and checks, and resume — do not redo unaffected planning. For example, «a call to the operator is now mandatory» contradicts an agreed no-operator outcome: pause the dependent entry work, ask that one question, keep independent children running, and let the answer change only the affected revision, tasks, and checks.

### Final check: assembled result against the original scenarios

Verification on the assembled build follows steps 6 and 8. Map every original scenario — including the negative and false-green ones — to evidence at the build SHA on the real surface. Green children are not acceptance: if every child is green but the entry itself is rejected on the real surface, that scenario is `fail`, the epic stays open, and the fix goes through `rework` or a follow-up. After the fix, a successful entry with evidence, re-verified on the assembled build, is what turns the row `pass`.

Report to the owner, in the parent or its closing comment, the final status per scenario and: what the user can now achieve; where and how each scenario was verified (build SHA, surface, evidence); what is unverified or `blocked`; what remains outside the epic; and the significant decisions from the journal.

The right to close the parent is checked separately from the evidence. Close the parent yourself only when the contract explicitly delegated objective closure on a complete Acceptance Pack **and** every mandatory scenario is `pass` (step 8). All rows `pass` without that delegation: present the evidence and leave the parent open for owner acceptance. Any `fail` or `blocked` row: leave it open and escalate with the facts.

## The loop

### 1. Pick from the frontier

List what is ready and unblocked, with no open blocker and no assignee. Query in [dependencies-and-frontier.md](dependencies-and-frontier.md).

Order by the repo's priority labels, then by age. Do not start with whatever is loudest in a chat.

Claim each picked issue with an assignee (`--add-assignee @me`) before any other work on it. The claim is the gate into step 2: immediately after claiming, re-check the recorded `BASE_SHA` and facts before spawning a worker or writing code. If the re-check breaks the promise or work stops, release the claim (`--remove-assignee @me`) and, if step 2 directs, move the issue to `needs-info`.

### 2. Re-check the facts — Repair the representation, preserve the promise

For a `ready-for-agent` issue, verify that it carries a recorded, resolvable `BASE_SHA` (`git rev-parse --verify <BASE_SHA>^{commit}` succeeds) before using the diff shortcut:

- `BASE_SHA` is recorded and resolvable, and either `HEAD == BASE_SHA` or `git diff --name-only <BASE_SHA>..HEAD -- <paths from Scope and Context>` exits 0 with empty output: facts still hold — skip recon scouts and carry the issue's brief sections (`Goal` through `Check`) directly into the worker brief.
- `BASE_SHA` is recorded and resolvable, and the diff touches paths named in `Scope` or `Context`: re-check only the affected facts at the current base commit (read the diff directly for 1–2 files, or run a `Depth: quick` scout). If the base moved, record the new SHA that was actually checked before spawning the worker.
- `BASE_SHA` is missing or unresolvable (or the diff command fails): do not treat empty output as untouched; re-check the issue's facts against the current base commit (read directly for 1–2 files, or run a `Depth: quick` scout).
  - All facts still hold: record the new SHA checked, then carry the brief sections into the worker brief (adjusting `Context`, `Scope`, or `Check` only if base moved or the issue splits into sequential briefs).
  - A representation fact fails and the promise is unchanged: repair the technical representation freely — rewrite the affected `Context`/`Scope`/`Check` or choose an equivalent approach — and record `old → new` in a comment, then continue. Tactical drift is the Lead's to judge: there is no rigid file-count cap. Hold the promise intact: keep every check at full strength, keep live surfaces live (synthetic mocks stay out), and keep `Locked decisions`, non-goals, methodology, and live `Acceptance` as written.
  - Reality breaks the promise, or the fix needs an unrecorded owner choice: comment with the question, release the claim (`--remove-assignee @me`), set `needs-info`, next issue.

The boundary is the promise, not the wording: change the representation freely, bring promise breaks to the owner.

### 3. Assemble a batch

A batch is every ready issue outside an epic, carried by one PR.

- When the repo has a batching script, run it: its output is the plan. Show it to the decision owner, who approves or trims the batch. Do not cut batches by hand.
- One PR per batch, one commit per issue. The commit message names the issue number.
- No size limit. The owner trims the batch when its hot spots will not fit one reading.
- The batch's risk tier is the highest tier among its issues. The gate for that tier runs once, for the whole batch.
- Independent epic subtasks land as their own compact PRs — into the default branch when safe, or into `epic/<name>` when the feature ships together — each passing the gate for its tier under the [`pr-risk` review policy](../../pr-risk/references/review-policy.md). After a subtask PR merges, its sub-issue closes by default — `Closes #N` auto-closes only when the PR targets the repository's default branch, while PRs targeting any non-default branch (including `epic/<name>`) must close each landed issue manually immediately after merge with a comment stating what landed and what verified it — so dependent intra-epic subtasks unblock in the frontier; the parent epic stays open for final integration and owner acceptance (a post-merge defect reopens the sub-issue or files a `rework` follow-up).
- Use a single assembled epic branch only for small, indivisible epics (roughly up to 3–5K LOC total): all child commits onto `epic/<name>` → the gate for the assembled diff's tier per [`pr-risk`](../../pr-risk/references/review-policy.md) (review rounds, High PR separation, and re-review counts are owned there, not restated here) → merge into a known non-auto-deploying target, or explicit owner confirmation on the exact commit when the target auto-deploys to live production → stand verification and owner acceptance before deploy.
- A cohesive High feature or small epic is not split into serial High PRs merely for tier reasons; PR separation follows the [`pr-risk` review policy](../../pr-risk/references/review-policy.md).
- On a small assembled epic branch, the worker's `Check` plus the lead's diff review accepts each intermediate subtask; heavy e2e for an epic runs once on the final integration PR, not per subtask.
- Order for a batch: all commits → review → fixes → affected e2e (when set up) → merge (or owner's commit approval when merging into a branch that auto-deploys to live production). When an explicit commit approval is required, nothing changes after it.
- Review an assembled batch commit by commit (each commit against its issue, then the seams between commits in the whole diff), as the [`pr-risk` review policy](../../pr-risk/references/review-policy.md) and review brief prescribe.
- An issue that fails review leaves the batch: revert its commit or rebuild the branch without it, and apply `rework`. The rest go on.

- Parallel waves are the default for all independent work: every disjoint `ready-for-agent` issue, and every disjoint non-trivial slice of one issue with a fixed contract and non-overlapping `Scope`, runs in its own `hd wt` worktree in parallel (pipelined review, `hd wait --any`), with no artificial cap on concurrent writers or open PRs: see [parallel-waves.md](parallel-waves.md). Serialization is the explicit exception, only for: overlapping `Scope` or a shared hotspot, an open `blocked_by` edge, a trivial `xs` edit, a tightly coupled module, or an explicit owner request. Even when writers must serialize, pipeline the next task's `scout`/brief preparation alongside the current PR's review and gates. Parallel worktrees govern execution, not PR shape: commits from an approved batch are integrated onto the shared batch branch for one gate and one batch PR; commits from a multi-slice issue are integrated onto the issue branch for one gate and one PR; small assembled epic commits go to `epic/<name>` for one PR; independent unbatched issues and large epics (>3–5K LOC) land via pipelined individual PRs. Keep single tightly-coupled modules and trivial `xs` edits in one worker; never split by file count into serial workers.

### 4. Implement and check

Worker brief format, `Check:`/`Red:` discipline, `Scope:` authorization, and gate placement are owned by the [`brief` skill](../../brief/SKILL.md) — follow it instead of restating it here; the lead confirms brief compliance before submitting. Issue-side invariants that stay in this loop: for migrations or ports, require a 1-to-1 mapping of legacy cases to new tests before accepting `done`; when a change crosses a stateful seam between issues, include at least one negative or cross-boundary runtime integration test; for epics or High features coupled to an external media stream, third-party format, or physical device, require at least one end-to-end check against a real captured artifact/stream or live device (not synthetic fixtures alone) plus a safe diagnostic reason code on failure instead of a generic `failed`. What evidence a PR needs beyond the worker's `Check` (test output, screenshot, rollback, e2e) is decided by the [`pr-risk` review policy](../../pr-risk/references/review-policy.md).

A UI screenshot is evidence for a UI change. Before showing a UI change to the owner, verify the rendered result per [../../herdr-delegate/references/ui.md](../../herdr-delegate/references/ui.md), the single source of truth for UI verification (approved reference comparison, applicable edge states, multi-screen/shared-shell navigation and focus checks). Slots that do not apply follow the [`pr-risk` review policy](../../pr-risk/references/review-policy.md).

### 5. Open the PR

- Title names the outcome, not the file.
- Body carries: what changed, the risk tier and the paths that set it, the evidence the policy asks for, the issues it touches, and a rollback line for high risk.
- Close on merge is the default for regular issues and epic sub-issues: `Closes #N` auto-closes only when the PR targets the repository's default branch. Use `Refs #N` without closing only for the parent epic, which stays open until all waves and final acceptance complete. PRs targeting any non-default branch (including `epic/<name>`) must close each landed issue manually immediately after merge with a comment stating what landed and what verified it.
- Reviewer counts, review rounds, and re-review limits follow the [`pr-risk` review policy](../../pr-risk/references/review-policy.md); they are not restated here. When an explicit owner commit approval is required (live auto-deploy target or owner-gated merge), the policy's one-commit rule applies.

### 6. Pass the gate and verify the stand

The gate depends on the risk tier and is defined by the [`pr-risk` review policy](../../pr-risk/references/review-policy.md), the single source of truth for tiers, reviewers, evidence, escalation, and merge gates. This skill does not restate it: if the diff's tier is above the expected tier from the issue, follow the policy's escalation rule before review, and never lower a tier to pass a gate.

After review fixes land on the final assembled revision — for a UI feature, a High change without automated e2e, or the final assembled epic/batch — verify once:

- **Epic with a terminal Acceptance / Holdout child (>2 implementation sub-issues, excluding the terminal child from the count):** run the terminal `Acceptance / Holdout` child once on the assembled post-review-fix build, executed by a fresh observe-only `sidekick` (no fixes, no snapshot updates; the author never certifies its own change). It fills the `## Acceptance Pack` table (`Scenario | Build SHA & surface | Expected vs actual | Status | Evidence`) in the epic container (or the closing comment) — one row per scenario from the Epic Contract's live holdout scenarios — so screenshots, captures, and measurements stay scannable in one table. Reserved holdout inputs are delivered directly to the fresh observe-only `sidekick` at verification time, not published in the shared parent or leaf issues. Post-Holdout fixes stay bounded: a worker fixes the finding, the lead verifies the fix diff, and a fresh observe-only rerun covers only the affected scenarios — no extra review round beyond what the [`pr-risk` review policy](../../pr-risk/references/review-policy.md) specifies. Escalate residual failures to the owner. This replaces duplicate ad-hoc stand verification per leaf or subtask.
- **Smaller epics (≤2 implementation sub-issues), non-epic UI, High, or batch:** run one sidekick stand verification against the live local or preview stand (browser or real API requests covering the spec's `Acceptance` flow with screenshots/output), then hand that verified stand and a short report to the owner for final acceptance and, before any live deploy, deploy confirmation.

Skip stand smoke-checks on routine backend subtasks when `check`, integration tests, and review already pass.

When hosted CI (e.g. GitHub Actions) is blocked by an account billing or quota limit on a target branch without branch protection or live auto-deploy (excluding release PRs, which remain gated by [`pr-risk` review policy](../../pr-risk/references/review-policy.md)), run the exact CI equivalent locally on the final commit SHA and record the billing block and local results in the PR. Merging without hosted CI follows the policy's merge gate directly: allowed only into a known non-auto-deploying target branch once equivalent checks pass; merging into a live auto-deploying branch still needs explicit owner confirmation on the exact commit. Escalate only when no local equivalent exists or the target's deploy status is unknown.

### 7. Deploy and watch

A merge is not a deploy. After the deploy, high-risk changes get the first-hour watch named in the Workflow section: errors, failed deliveries, queue depth, whatever that command checks, plus rollback instructions ready.

### 8. Record acceptance

The decision owner checks the behavior where they use it and comments with what they checked. That comment is the acceptance record.

- Regular issues and epic sub-issues already closed on merge (step 5). The owner's acceptance comment is still recorded when they check the behavior — on the closed issue, as the record that merged work was also right; closing on merge alone never counts as acceptance.
- The parent epic stays open until every wave is integrated and final acceptance completes under the contract's **Rollout & acceptance mode**: by default the evidence is delivered and the owner accepts, then the lead closes the epic. When the contract delegates objective closure on a complete Acceptance Pack, the lead closes only when every mandatory scenario row is `pass`. Any `fail` or `blocked` row keeps the epic open and escalates to the owner for an explicit decision (fix, waive, or re-plan) — never close on a pack with a `fail` or `blocked` row.
- When closing an epic or handing off a user-facing build, include a concise 3–5 bullet product changelog stating what the user will actually see/use now and what was intentionally deferred to a follow-up epic.
- When acceptance finds a defect — on a closed regular issue, a closed sub-issue, or the open parent epic — apply `rework`, reopen the issue or file a `rework` follow-up, and run the rework pass below.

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

Calibration lives in [estimation.md](estimation.md): count slots committed versus slots closed and the share of closed issues carrying `rework`, and compare with what was committed at the start of the cycle — absolute hours stay out of it. The per-cycle rework question is the one the main skill, step 6, asks per item: which layer should have caught it — capture, readiness, the execution guardrail, review, or a decision nobody recorded? Fix that source (a test, a lint rule, a review brief question, an agent-instructions line, or an ADR); a finding caught twice becomes a check. If `rework` keeps growing, the process is leaking at that layer and another reminder will not fix it.

## Estimates in the loop

The size on the issue is human attention, not machine time. It tells you how many issues fit in a cycle, not how long a model takes to type. See [estimation.md](estimation.md).
