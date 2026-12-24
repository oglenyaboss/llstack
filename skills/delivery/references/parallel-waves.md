# Run the authorized frontier

For an epic, read all its children before choosing work:

```bash
repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)
gh api --paginate "repos/$repo/issues/$PARENT/sub_issues" \
  --jq '.[] | [.number, .state, [.labels[].name], [.assignees[].login], .issue_dependencies_summary.blocked_by]'
```

Use the exact mapped `ready-for-agent` label. Parents are never candidates. A single issue or batch is limited to the requested set. Respect repo priority then age. If native dependencies are unavailable by design, verify the reciprocal parent list and each recorded blocker manually.

GitHub counts open blockers, not all edges. Confirm any uncertain edge with `gh api --paginate "repos/$repo/issues/$N/dependencies/blocked_by"`. An open blocker counts as satisfied **only** on a single assembled epic branch when the blocker is internal and its verified commit is integrated on that branch. Record the SHA. An unknown blocker state is not permission to start.

## Waves

1. Integrate Wave 0's shared interfaces and prove access to the actual acceptance surface. If blocked, record the missing capability and hold dependent work.
2. Run independent, disjoint slices concurrently. Serialize only for dependencies, shared paths or hidden coupling, a trivial edit, or owner direction. Prepare the next brief alongside review. Return conflicts to the author for resolution and rechecking.
3. Integrate the leaves. The named seam owner verifies cross-module behavior before the independent final check.

In Herdr use one worker per managed worktree, pinned to the verified base or integrated epic SHA; pass `--epic <EPIC_N> --issue <TASK_N>` to `hd spawn` so the live status comment links each worker to its task. Submit each brief with `hd ask <name> @brief.md --no-wait --timeout 540000`; handle the first completion with `hd wait --any <names...> --timeout 540000`. Keep the epic's pinned status comment current with `scripts/epic_status.py sync --epic <EPIC_N> --best-effort` on wave/task checkpoints and `scripts/epic_status.py watch --epic <EPIC_N> --best-effort` while workers are live. Verify each diff and checks before committing. Release worktrees only after integration. Without Herdr preserve the same ownership, permissions and verification.

## Leaf dispatcher (`scripts/leaf_run.py`)

For a wave of lead-selected independent PR leaves, `scripts/leaf_run.py` runs the whole `worker -> review-pack -> review-a` pipeline concurrently and returns one compact JSON evidence packet per leaf (no default concurrency cap; `--concurrency N` caps batches).

```bash
python3 <delivery skill dir>/scripts/leaf_run.py \
  --manifest <leaves.json> --base <B> \
  --hd <hd> --review-pack <pr-risk skill dir>/scripts/review_pack.py \
  --review-brief-template <pr-risk skill dir>/references/review-brief.md \
  [--epic <EPIC_N>] [--concurrency <N>]
```

Each manifest leaf carries `id`, `name`, `issue`, `brief` (or `brief_text`), recorded `base_sha`, `scope`, `context`, and optional `spec` / `require_red`. `--hd`, `--review-pack` and `--review-brief-template` are required explicit paths (validated before any worker is dispatched and persisted for resume; nothing is discovered from a sibling skill). The dispatcher resolves `--base` to its commit SHA and uses that pinned SHA for `hd wt create` and `review_pack.py`, then first checks every `BASE_SHA` against it on its Scope+Context paths: a stale leaf ends as `stale_base` with the touched paths and is never spawned, while siblings proceed. Valid workers launch together (only `hd wt create` is serialized behind a short lock) and advance only on the durable `hd result --json` payload — a non-`ok` outcome, a failed/missing mandatory gate, or `blocked_ui`/`failed`/`needs_decision` halts that leaf as `worker_failed` with no reviewer. Workers and reviewers share one mixed `hd wait --any` loop: each settlement is processed and persisted immediately (a finished `low` leaf finalizes at once; a `medium`/`high` leaf is packed and its `review-a` launched without waiting for slow siblings). Before packing, before launching the reviewer, and after the review, the worktree tree must still equal the worker's durable `tree_snapshot`; drift halts the leaf as `needs_lead`. `low` stops at `ready_for_lead` with no reviewer; `medium`/`high` stop there only with a non-empty reviewer payload on disk and `claims.ran` true, `skipped` false, `ok` true and `autofix_skipped` false (`review_invalidated` on mutation during review, `needs_lead` on an unclassified tier or untrusted claims). Packets carry both worker `gates` and `reviewer_gates`. Resume with `--resume <wave-id>` (persisted repo, pinned base SHA and tool paths are reused): state at `${XDG_CACHE_HOME:-$HOME/.cache}/llstack/leaf-run/<wave-id>.json` reconciles submitted `ask_id`s via `hd wait --any` + `hd result --json --ask-id` without re-sending briefs or dropping sibling packets. The dispatcher stops before any commit/push/land: the lead reviews each packet's diff, tests and review artifacts first.

## PR boundaries

Worktrees isolate writers. They do not determine the number of PRs.

- Independent epic tasks: compact PRs, each with its own gates. Pipeline review as each finishes.
- Multiple slices of one issue: integrate commits on the issue branch and gate once.
- Small indivisible epic (roughly up to 3–5K LOC): use the agreed `epic/<name>` branch. Accept intermediate commits by focused checks and diff review. Run full gates and heavy e2e on the final integration PR. Only its merge closes implementation children.

Use [verification](verification.md) for merge, stand checks and acceptance.
