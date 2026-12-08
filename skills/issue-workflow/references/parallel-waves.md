# Parallel waves and pipelined review

Default execution protocol for 2–3 disjoint `ready-for-agent` issues or 2–3 disjoint non-trivial slices of one issue with a fixed contract and non-overlapping `Scope`: each runs in its own `hd wt` worktree, with review pipelined alongside active workers and `hd wait --any` across workers and reviewers. Tightly coupled modules and trivial `xs` edits stay in one worker.

## Boundary and admission rules

- **1 slice = 1 worker:** parallelize between disjoint `ready-for-agent` issues or between disjoint non-trivial slices of one issue whose contract is fixed and whose `Scope` files do not overlap. Keep tightly coupled modules and trivial `xs` edits in one worker; never split by file count into serial workers.
- **Disjoint ownership:** two issues may enter the same wave only when they have no `blocked_by` relationship, no literal file overlap in `Scope`, and no shared hotspot (`index.ts`, router/registry, `pyproject.toml`, DB schema/migrations, lockfiles) or hidden semantic coupling.
- **Concurrency cap:** run **`N = 2–3`** concurrent writers (hard max **4**). Do not parallelize `xs` edits, heavily asymmetric pairs (e.g., a 2-minute doc edit alongside a 20-minute implementation), or tightly coupled layers — stay serial when coordination and rebase overhead exceed the work.
- **Native graph wins:** GitHub `blocked_by` dependencies (`issue_dependencies_summary.blocked_by == 0`) determine what is startable for independent PRs; on an assembled `epic/<name>` branch whose children ship together in one PR, an open intra-epic blocker is satisfied once its verified commit is integrated onto `epic/<name>`. The epic's Mermaid DAG and wave table in [../templates/epic-container.md](../templates/epic-container.md) document and visualize those edges.

## Wave anatomy (planned at Readiness)

Multi-subtask epics (>2 children) are decomposed at Readiness; when the owner explicitly requests a spec `skeptic`, audit the whole set in one static pass ([spec-review.md](spec-review.md)) — otherwise no skeptic pass is required:

1. **Wave 0 (Foundation / Contract, serial):** shared types, schemas, interfaces, migrations, test/linter path registration (`pyproject.toml`, etc.), registries, and seam test skeletons land first so parallel leaves build on a fixed contract.
2. **Wave 1..K (Disjoint Leaves, parallel):** independent `s`/`m` issues blocked only on Wave 0 (not on each other), each owning distinct files.
3. **Seam Owner (serial convergence):** one explicit final issue (or the epic's integration PR) exercises cross-module runtime seams end-to-end — including at least one negative or boundary runtime test on stateful seams — catching coupling breaks that pass each leaf's isolated unit tests.

## Event-driven loop (`hd wt` + `hd wait --any`)

1. **Preflight each candidate:** verify `blocked_by == 0` (or, on an assembled `epic/<name>` branch, that every open intra-epic blocker is already verified and integrated on `epic/<name>`), claim with `--add-assignee @me`, re-check facts per [execution-loop.md](execution-loop.md) step 2 (skip recon scouts when `BASE_SHA` is recorded/resolvable and `BASE_SHA..HEAD` does not touch `Scope` or `Context`), and double-check that no two issues in the active wave share a file in `Scope`.
2. **Isolate worktrees:** create one managed worktree per wave issue pinned explicitly to the verified target base ref or SHA (`hd wt create <wt-name> --base <target-ref-or-sha>`, e.g., `epic/<name>` containing Wave 0 or `origin/main` — never rely on the default primary checkout base), and spawn one worker per worktree (`hd spawn <worker> worker --wt <wt-name>`).
3. **Fan out without blocking:** submit every brief in the wave synchronously with `hd ask <worker> @brief.md --no-wait` so brief or gate rejections surface immediately.
4. **Single event loop across workers and reviewers:** wait on **all active workers and active reviewers together** in one call:
   ```sh
   hd wait --any <active-worker-or-reviewer-names...> --timeout 600000
   ```
   Act on the first finished agent immediately; do not wait for stragglers before verifying or launching review.
5. **Handle completions by review shape:**
   - **Commit before packing or integrating:** workers leave verified edits uncommitted by default, while `review_pack.py` reads committed `<base>...HEAD` and integration needs a commit. Once a worker finishes `done` and the lead verifies its diff + full test files, commit the verified issue diff on that worktree's branch (naming `#N`) before packing or integrating it.
   - **Independent issues or large epics (>3–5K LOC) — pipelined PRs:** classify the committed diff with `risk.py`. For Medium/High diffs, immediately generate `review_pack.py --base <target-ref-or-sha>` inside that worktree, spawn `rv-<n>` (`hd spawn rv-<n> reviewer --wt <wt-name>`), and submit its brief synchronously (`hd ask rv-<n> @review-brief.md --no-wait`) before adding `rv-<n>` to the next `hd wait --any` group **while sibling workers continue coding in their worktrees**. Low-tier sub-issues skip the reviewer. Land each reviewed sub-issue via its own compact PR (into `main` when safe, or `epic/<name>`), record what landed and close the sub-issue on merge into `epic/<name>` to unblock dependent issues in GitHub, and start the next disjoint ready issue as soon as a writer slot opens.
   - **Small, indivisible epics (≤3–5K LOC, 2–4 sub-issues) — single assembled branch:** workers execute in parallel in their own `hd wt` checkouts; as each worker finishes and passes lead verification, commit it in its worktree and integrate that commit onto `epic/<name>` (cherry-pick or merge), recording the integrated SHA so dependent intra-epic waves can branch from updated `epic/<name>` while keeping child issues open until the PR merges. Once all leaves and seam tests are integrated, classify `epic/<name>` with `risk.py` and run the review gate for its actual tier (0 reviewers for Low; 1 strong reviewer via `review_pack.py` for Medium/High) before opening the single PR.
6. **Conflict ownership:** do not spawn a dedicated integrator agent. When the base branch moves and a leaf branch hits rebase/merge conflicts, send the rebase + conflict resolution back to the **authoring worker in its own worktree** and re-run its `Check`.
7. **Cleanup:** `hd stop` finished one-shot agents and `hd wt rm <wt-name>` once a worktree's branch is merged or no longer needed. Release issue assignees if work stops without a PR.
