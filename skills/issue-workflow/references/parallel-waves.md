# Parallel waves and pipelined review (opt-in)

Opt-in execution protocol for running strictly disjoint `ready-for-agent` issues in parallel git worktrees and pipelining review alongside active workers. The default loop in [execution-loop.md](execution-loop.md) stays serial until this protocol is validated across 3–5 real multi-issue runs against serial baselines.

## Boundary and admission rules

- **1 issue = 1 worker:** parallelize only **between** `ready-for-agent` issues, never by splitting a single issue across two workers on the fly.
- **Disjoint ownership:** two issues may enter the same wave only when they have no `blocked_by` relationship, no literal file overlap in `Scope`, and no shared hotspot (`index.ts`, router/registry, DB schema/migrations, lockfiles) or hidden semantic coupling.
- **Concurrency cap:** run **`N = 2–3`** concurrent writers (hard max **4**). Do not parallelize `xs` edits or tightly coupled layers — stay serial when coordination and rebase overhead exceed the work.
- **Native graph wins:** GitHub `blocked_by` dependencies (`issue_dependencies_summary.blocked_by == 0`) determine what is startable; the epic's Mermaid DAG and wave table in [../templates/epic-container.md](../templates/epic-container.md) document and visualize those edges.

## Wave anatomy (planned at Readiness)

Multi-subtask epics (>2 children) are decomposed at Readiness and audited as one batch by `skeptic` ([spec-review.md](spec-review.md)):

1. **Wave 0 (Foundation / Contract, serial):** shared types, schemas, interfaces, migrations, registries, and seam test skeletons land first so parallel leaves build on a fixed contract.
2. **Wave 1..K (Disjoint Leaves, parallel):** independent `s`/`m` issues blocked only on Wave 0 (not on each other), each owning distinct files.
3. **Seam Owner (serial convergence):** one explicit final issue (or the epic's integration PR) exercises cross-module runtime seams end-to-end, catching coupling breaks that pass each leaf's isolated unit tests.

## Event-driven loop (`hd wt` + `hd wait --any`)

1. **Preflight each candidate:** verify `blocked_by == 0`, claim with `--add-assignee @me`, re-check facts per [execution-loop.md](execution-loop.md) step 2 (skip recon scouts when `BASE_SHA` is recorded/resolvable and `BASE_SHA..HEAD` does not touch `Scope` or `Context`), and double-check that no two issues in the active wave share a file in `Scope`.
2. **Isolate worktrees:** create one managed worktree per wave issue (`hd wt create <wt-name>`) branched from the current base (`main` or `epic/<name>`), and spawn one worker per worktree (`hd spawn <worker> worker --wt <wt-name>`).
3. **Fan out without blocking:** submit every brief in the wave synchronously with `hd ask <worker> @brief.md --no-wait` so brief or gate rejections surface immediately.
4. **Single event loop across workers and reviewers:** wait on **all active workers and active reviewers together** in one call:
   ```sh
   hd wait --any <active-worker-or-reviewer-names...> --timeout 600000
   ```
   Act on the first finished agent immediately; do not wait for stragglers before verifying or launching review.
5. **Handle completions by review shape:**
   - **Independent issues or large epics (>3–5K LOC) — pipelined PRs:** when a worker finishes `done` and the lead verifies its diff + full test files, immediately generate `review_pack.py` inside that worktree and spawn `rv-<n>` (`reviewer`) in the same worktree (`--wt <wt-name>`) **while sibling workers continue coding in their worktrees** (add `rv-<n>` to the next `hd wait --any` group). Low-tier sub-issues skip the reviewer. Land each reviewed sub-issue via its own compact PR (into `main` when safe, or `epic/<name>`), close the sub-issue on merge into `epic/<name>` to unblock dependent issues, and start the next disjoint ready issue as soon as a writer slot opens.
   - **Compact epics (≤3–5K LOC, 2–4 sub-issues) — single assembled branch:** workers execute in parallel in their own `hd wt` checkouts; as each worker finishes and passes lead verification, integrate its commits into `epic/<name>` (cherry-pick or merge). Once the wave's leaves are integrated (and seam tests pass), run **one** strong review via `review_pack.py` on `epic/<name>` before opening the single PR.
6. **Conflict ownership:** do not spawn a dedicated integrator agent. When the base branch moves and a leaf branch hits rebase/merge conflicts, send the rebase + conflict resolution back to the **authoring worker in its own worktree** and re-run its `Check`.
7. **Cleanup:** `hd stop` finished one-shot agents and `hd wt rm <wt-name>` once a worktree's branch is merged or no longer needed. Release issue assignees if work stops without a PR.

## Validation metrics (opt-in → default gate)

Before promoting parallel waves from opt-in to the default loop, record at least **3–5 real multi-issue runs** (paired against serial baselines from `journal.jsonl` / session logs):

- wall-clock time (`T_wall`) and speedup (`serial T_wall / waves T_wall`);
- number of rebase/merge conflicts and time spent resolving them;
- coupling breaks caught in review or seam integration after worker tests passed;
- lead context peak (`ctx`) and any model provider concurrency/rate-limit errors.
