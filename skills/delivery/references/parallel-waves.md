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

Each manifest leaf carries `id`, `name`, `issue`, `brief` (or `brief_text`), recorded `base_sha`, `scope`, `context`, and optional `spec` / `require_red` / `expected_risk` (`low`/`medium`/`high`; a brief line `Expected risk: medium via ...` declares the same ceiling, and a conflict between the two keeps the lower value with a diagnostic — never a silently raised ceiling; absent both, legacy behavior applies).

- Tools: `--hd`, `--review-pack` and `--review-brief-template` are required explicit paths, validated before dispatch and persisted for resume; nothing is discovered from a sibling skill. `--hd` has no default for new waves: a bare name is resolved through PATH once and persisted absolute, so resume cannot switch implementations mid-wave. The dispatcher resolves `--base` to its commit SHA and uses that pinned SHA for `hd wt create` and `review_pack.py`, then first checks every `BASE_SHA` against it on its Scope+Context paths: a stale leaf ends as `stale_base` with the touched paths and is never spawned, while siblings proceed.
- Workers: valid workers launch together (only `hd wt create` is serialized behind a short lock) and advance only on the durable `hd result --json` payload — a non-`ok` outcome, a failed/missing mandatory gate, contradictory gate evidence (claims `bad`/`found` nonzero, or Red `ran` with `exit_code` 0), `scope.base_diverged`, an actual worktree HEAD other than the pinned base, or `blocked_ui`/`failed`/`needs_decision` halts that leaf as `worker_failed` with no reviewer.
- Submissions: `hd ask <name> @brief --no-wait --timeout <ms> --json` (reviewer also `--pinned-reviewer`: hd enforces configured `review-a`, explicit model, no fallback). `ask_id`/`role`/`model` persist at dispatch; a lost response reconciles by name exactly once, never re-sent. Reviewer role/model are never adopted from its result — a lost pin fails closed (`needs_lead`).
- Waits: workers and reviewers share one mixed `hd wait --any` loop; a `blocked_ui` section hands its leaf to the lead (`needs_lead`, reason preserved) without cancelling or blocking siblings, and a still-working sibling is never counted stale: each settlement is processed and persisted immediately (a finished `low` leaf finalizes at once; a `medium`/`high` leaf is packed and its `review-a` launched without waiting for slow siblings).
- Integrity: before packing, before launching the reviewer, and when the reviewer finishes, worktree HEAD must still be the pinned base and the tree must still equal the worker's durable `tree_snapshot`; drift halts the leaf.
- Tiers: actual tier above the expected-risk ceiling halts as `needs_lead` before review. `low` → `ready_for_lead`, no reviewer. `medium`/`high` stop there only with: non-empty reviewer payload; persisted pinned identity matching the result (role `reviewer`, same model; missing fails closed, incl. resume); reviewer `base_tree`/`tree_snapshot` = worker snapshot; reviewer scope ran/ok/not-skipped, `changed`/`outside` empty, `base_diverged` false; claims ran/not-skipped/ok, `autofix_skipped` false, `bad`/`found` zero; non-contradictory Red. Mutation during review → `review_invalidated`; untrusted tier/claims/scope/identity or missing evidence → `needs_lead`.
- Evidence: pack (and sibling spill patch when truncated or marked) re-validated readable/non-empty on resume and before readiness — paths are never read out of pack text. Worker/reviewer briefs live in `worker/` and `reviewer/` directories, so ids `a`/`a-review` cannot overwrite each other.
- Packets: worker and `reviewer_gates`, actual reviewer `model`/`role`, `expected_risk`, `test_paths` aligned with hd Red candidates. Resume with `--resume <wave-id>` (persisted repo, pinned base SHA and tool paths are reused): state at `${XDG_CACHE_HOME:-$HOME/.cache}/llstack/leaf-run/<wave-id>.json` reconciles submitted `ask_id`s via `hd wait --any` + `hd result --json --ask-id` without re-sending briefs or dropping sibling packets. The dispatcher stops before any commit/push/land: the lead reviews each packet's diff, tests and review artifacts first.

## PR boundaries

Worktrees isolate writers. They do not determine the number of PRs.

- Independent epic tasks: compact PRs, each with its own gates. Pipeline review as each finishes.
- Multiple slices of one issue: integrate commits on the issue branch and gate once.
- Small indivisible epic (roughly up to 3–5K LOC): use the agreed `epic/<name>` branch. Accept intermediate commits by focused checks and diff review. Run full gates and heavy e2e on the final integration PR. Only its merge closes implementation children.

Use [verification](verification.md) for merge, stand checks and acceptance.
