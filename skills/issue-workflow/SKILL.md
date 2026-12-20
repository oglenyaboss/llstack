---
name: issue-workflow
description: Use when capturing, triaging, or executing GitHub issues. Capture is not readiness; this skill holds the readiness gate and the execution guardrail.
---

# Issue workflow

One rule carries the rest: **capture is not readiness**. An issue that exists is a claim someone wrote down, not permission to execute it.

Readiness means four things are true at the base commit:

1. every factual claim in the body checks out against the code at that commit,
2. acceptance cases are written as observable outcomes,
3. the owner decision is recorded in the owner's words, or the issue needs no decision,
4. expected risk is estimated from `.github/risk-tiers.yml`.

Execution is separate from all four. The repo's permissions and the review policy decide whether a change may be pushed or merged.

## Project values

Read the `Workflow` section of the project's agent instructions (CLAUDE.md or AGENTS.md) before acting: decision owner, base branch, label names, check command, and the GitHub Project when there is one.

Without that section, the owner is the user you are working for, the base is `origin/HEAD`, and the labels carry the role names below. The role names are canonical; a repo may map them to its own label strings in the Workflow section, and then you apply the mapped string. A missing value you need is a question to the owner, never a guess.

## Roles

| Role | Asserts | Does not assert |
|---|---|---|
| `needs-triage` | Someone captured it. | That any factual claim is true. |
| `needs-info` | It is blocked on a decision, or a stated fact failed a check. | That the rest of the body is right. |
| `ready-for-planning` | The owner approved a specific revision of the product spec (`D<n>`) on this parent. The epic is not planned yet. | That planning has started, or that anything is executable. |
| `ready-for-delivery` | On this parent, slicing, dependencies, and coverage are verified. The plan is ready; the container is still not a work item. | That delivery has started, or that the parent may be queued or assigned. |
| `ready-for-agent` | The four readiness conditions hold at the recorded commit for this executable leaf or single task. | Permission to push, merge, or deploy. |
| `ready-for-human` | The same, plus a recorded reason an agent cannot do it. | That a human has started. |
| `wontfix` | Closed, with the reason in a comment. | That the work is impossible later. |

One state role at a time. `rework` is a marker, not a state: it flags an issue or PR that was redone, reverted, or hotfixed after merge. On a parent the state sequence is `needs-info` → `ready-for-planning` → `ready-for-delivery`; a parent never carries `ready-for-agent`. Swapping a state label swaps only that label — `rework` and other non-state labels stay. `ready-for-agent` belongs to executable leaves and single tasks, inside an epic only to that epic's own children, and a frontier query never widens it to `ready-for-*`.

## Entrances: intent is not state

Labels record state; they are not commands, and the queue never starts a stage by itself. A stage starts only on the owner's manual instruction naming it. For new ambiguous product work there are three independent entrances, and each stops at its boundary even under a general mandate to work autonomously:

1. **Discovery** — the owner approves or rejects a presented `D<n>` product revision. Approval («да ок. газ» to that exact revision, with the agreed transition) moves only that issue `needs-info` → `ready-for-planning`. It starts no planning, creates no children, and writes no code. Details: [references/discovery.md](references/discovery.md).
2. **Planning** — «Подготовь эпик из #N». A fresh lead verifies which revision the verbatim decision approves, adds the engineering plan to the same issue without rewriting the agreed part, slices executable children with dependencies and coverage, then moves the parent to `ready-for-delivery` and stops: no implementation, no PRs, no delivery. Details: [references/planning.md](references/planning.md).
3. **Delivery** — «Реализуй #N» when the plan is ready. Execute per [references/execution-loop.md](references/execution-loop.md) and verify the assembled result against the original scenarios, not the count of closed PRs. The parent is never claimed or queued; only its executable leaves are.

One issue holds the whole record: `D<n>` carries the original goal, outcomes and constraints, and scenario IDs, plus the owner's verbatim decision and the revision it approves; the engineering plan, coverage, status, journal, and Acceptance Pack live beside it — stage detail belongs to the stage references above.

Short routes are unchanged: a clear small fix goes straight to a PR or through Capture → Triage → Readiness → Execution as a single task, existing ready work and epics are not re-registered, and a tracker without the two stage labels keeps the previous route working (a missing stage label blocks only the transition that needs it — report the missing role, never invent one). An already-ready task, or a legacy epic that predates the stage labels, implements on the owner's explicit instruction by the previous route — its own free `ready-for-agent` leaves under the entry check in [references/execution-loop.md](references/execution-loop.md) — with no new Discovery, no Planning registration and no stage labels demanded. No entrance applies to work outside its kind: Discovery is for new ambiguous product work, not for batch tickets.

## The path

### 1. Capture

Thirty seconds. Write what was seen, where, and the reporter's words, without interpretation. Apply `needs-triage` when no decision is needed. Apply `needs-info` and add a question when a decision is needed. Capture is for work that is planned, deferred, or handed off; a small fix handled inline in the current session goes straight to a PR under `pr-risk` without opening an issue.

Do not write acceptance cases at capture. Do not write a decision the owner has not given.

Template: [templates/issue-capture.md](templates/issue-capture.md). Done when the body names the observation, the location, and the reporter's words (a decision ticket also carries the question with options and a recommendation), and no other content is added speculatively.

### 2. Triage

Work the `needs-triage` queue in one pass. For each issue, decide whether a decision is required. The conditions are in [references/readiness.md](references/readiness.md). A decision ticket moves to `needs-info` with the question. The rest stay in triage until the readiness pass. For an epic parent, owner approval of a specific `D<n>` revision replaces `needs-info` with `ready-for-planning` — a state change only, not the start of Planning (see Entrances); verified planning later replaces it with `ready-for-delivery`.

Done when every captured issue has exactly one state role, and every `needs-info` issue has a question someone can answer.

### 3. Readiness

Fetch the base branch, pin the commit, and check every factual claim against that commit. Record the citation and the SHA. Fill the sections per [templates/issue-ready.md](templates/issue-ready.md), with format and rules owned by the `brief` skill (`skills/brief/SKILL.md`). Copy the owner's answer verbatim into `Decisions`. Set the expected risk and the size.

Procedure: [references/readiness.md](references/readiness.md). For epics (>2 implementation sub-issues, excluding the terminal `Acceptance / Holdout` child from the implementation count), run pre-epic research first and record the signed 1-screen Epic Contract in the parent per [templates/epic-container.md](templates/epic-container.md) (see `Epic research & brainstorm` in [references/readiness.md](references/readiness.md)); children inherit its `L#` IDs and keep brief-aligned sections. Done when every claim has a `path:line` citation at the recorded SHA, the sections are complete (`Traps` and literal runtime `Acceptance` cases included), and the owner decision is either filled verbatim or marked as not required.

A fact that fails, or a choice that belongs to the owner, sends the issue to `needs-info` with the question in a comment. Do not write a guess into the body.

### 4. Execution

The first action after claiming a `ready-for-agent` issue is verifying that it records a resolvable `BASE_SHA` (`git rev-parse --verify <BASE_SHA>^{commit}` succeeds) and checking whether `git diff --name-only <BASE_SHA>..HEAD -- <Scope and Context paths>` exits 0 with empty output. When both hold, go straight to the worker with no recon scout; when paths were touched, re-check only the affected facts at the current base; without a valid recorded `BASE_SHA`, re-check the issue's facts against the current base. When reality differs, repair the technical representation freely — preserve the promise (`Locked decisions`, non-goals, methodology, live `Acceptance`) and record `old → new` in a comment. Send the issue to `needs-info` and move to the next issue only when reality breaks that promise or the fix needs an unrecorded owner choice. Procedure: [references/execution-loop.md](references/execution-loop.md) step 2.

Delivery starts only on the owner's instruction («Реализуй #N»); a `ready-for-delivery` parent in the tracker is readiness of the plan, not a queued job, and is never claimed — its free `ready-for-agent` leaves are the candidates. Batch selection, the PR shape, and the merge gate: [references/execution-loop.md](references/execution-loop.md) and [references/dependencies-and-frontier.md](references/dependencies-and-frontier.md). Parallel waves via `hd wt` + `hd wait --any` are the default for all independent `ready-for-agent` issues and disjoint slices of one issue with a fixed contract and non-overlapping `Scope`; serialization is the explicit exception — see [references/parallel-waves.md](references/parallel-waves.md).

### 5. Completion

Worker done, PR merged, deployed, and owner accepted are four different claims; the full ladder with evidence per stage lives in [references/execution-loop.md](references/execution-loop.md) (`The completion ladder`). Do not report "done" for work that reached only the merge stage; say which stage it reached.

Regular issues and epic sub-issues close on PR merge by default: the PR uses `Closes #N`, or the lead closes the issue immediately after merge with a short comment stating what landed and what verified it (check result, review or gate record). Merge closing a tracker item does not by itself prove deploy or owner acceptance. Only the parent epic stays open until all waves are integrated and final acceptance completes under its contract. A post-merge defect reopens the closed issue or opens a `rework` follow-up.

### 6. Rework

Apply `rework` to the issue or PR that had to be redone, reverted, or hotfixed after merge. The per-cycle rework pass — which layer should have caught it, and fixing that source — is detailed in [references/execution-loop.md](references/execution-loop.md) (`After the cycle`).

## Sizes and the plan

Size measures human attention to review, integrate, and accept, not code volume and not elapsed time. Record `xs`, `s`, or `m` as a label when the repo has size labels, otherwise as a line in the body. Split anything larger than `m` before taking it. Details: [references/estimation.md](references/estimation.md).

## The board

When the Workflow section names a GitHub Project, the board is a planning view over a subset of issues. Board status is not a readiness label, and a card in a Done column is not owner acceptance. Commands and quirks live in the `github-projects-api` skill. When it names none, ignore the board entirely; issues are the record.

## Review policy

Risk tiers, reviewers, evidence, and merge gates are owned by the `pr-risk` skill and its [review policy](../pr-risk/references/review-policy.md); the Workflow section binds them to local commands and owners. This skill estimates a tier and links to the policy instead of restating its gates. When an estimate and a gate disagree, the policy decides.

## Sources

What came from Matt Pocock's triage roles and what came from the author's process, with the changes: [references/sources.md](references/sources.md).
