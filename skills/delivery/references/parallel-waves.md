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

## PR boundaries

Worktrees isolate writers. They do not determine the number of PRs.

- Independent epic tasks: compact PRs, each with its own gates. Pipeline review as each finishes.
- Multiple slices of one issue: integrate commits on the issue branch and gate once.
- Small indivisible epic (roughly up to 3–5K LOC): use the agreed `epic/<name>` branch. Accept intermediate commits by focused checks and diff review. Run full gates and heavy e2e on the final integration PR. Only its merge closes implementation children.

Use [verification](verification.md) for merge, stand checks and acceptance.
