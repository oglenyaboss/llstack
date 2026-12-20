# Dependencies and the frontier

The frontier is the set of ready issues that nothing blocks. It is the only honest answer to "what can be started now".

## Native dependencies first

GitHub issue dependencies are the record. They show in the UI, they survive edits to the body, and they are what the frontier query reads.

Add an edge with the blocker's database id, not its number and not its node id:

```bash
OWNER_REPO=$(gh repo view --json nameWithOwner -q .nameWithOwner)
BLOCKER_DB_ID=$(gh api "repos/$OWNER_REPO/issues/$BLOCKER" --jq .id)
gh api --method POST "repos/$OWNER_REPO/issues/$BLOCKED/dependencies/blocked_by" -F issue_id="$BLOCKER_DB_ID"
```

A body line such as `Blocked by: #12` is the fallback for a tracker where dependencies are unavailable. It is not the default, because nothing enforces it and the issue still looks startable.

Read the blocker's state as well as the edge. GitHub reports `issue_dependencies_summary.blocked_by`, which counts open blockers only:

```bash
gh api "repos/$OWNER_REPO/issues/$N" --jq '.issue_dependencies_summary.blocked_by'
```

Zero means unblocked. A blocked issue whose blocker closed is unblocked, with no edit needed.

## Frontier query

Read only, no writes:

```bash
OWNER_REPO=$(gh repo view --json nameWithOwner -q .nameWithOwner)
READY=ready-for-agent   # this role exactly, or the label the Workflow section maps it to — never widen to ready-for-*: the glob would queue ready-for-planning / ready-for-delivery parents, which are stage signals on containers, not executable tasks

OUT="${TMPDIR:-/tmp}/llstack-ready.json"
gh issue list --state open --label "$READY" --limit 100 \
  --json number,title,labels,assignees,updatedAt > "$OUT"

python3 - "$OWNER_REPO" "$OUT" <<'PY'
import json, subprocess, sys
repo, path = sys.argv[1], sys.argv[2]
issues = json.load(open(path))
for issue in issues:
    if issue["assignees"]:
        continue
    n = issue["number"]
    blocked = subprocess.run(
        ["gh", "api", f"repos/{repo}/issues/{n}", "--jq", ".issue_dependencies_summary.blocked_by"],
        capture_output=True, text=True,
    ).stdout.strip() or "0"
    if blocked != "0":
        continue
    print(n, issue["title"])
PY
```

Order the result by the repo's priority labels, then by `updatedAt`. The first unblocked issue in that order is the next candidate.

For one epic, intersect this frontier with that parent's own sub-issues: candidates are only its executable children that carry `ready-for-agent` (mapped label applied), are unassigned, and have `blocked_by == 0`. Never pull another epic's children into this epic's queue, and never list the parent — its stage label (`ready-for-planning`, `ready-for-delivery`) and markers such as `rework` do not make it a candidate and are never stripped when a state label is swapped (see Containers). Listing candidates is not an instruction to start a stage: Delivery on the parent still needs the owner's manual «Реализуй #N».

The loop above makes one API call per ready issue. For a large queue, fetch `issue_dependencies_summary` by paging GraphQL instead. Do not guess the blocked state from the body text.

## Claiming

Assign yourself as the first write of the session, before any code work on the picked issue — and immediately after claiming, re-check the recorded `BASE_SHA` and facts per [execution-loop.md](execution-loop.md) step 2 before spawning a worker:

```bash
gh issue edit "$N" --add-assignee @me
```

Release it with `--remove-assignee @me` when you stop without a PR, or when the post-claim re-check sends the issue to `needs-info`.

## Containers

A large effort is a parent issue with sub-issues. The parent is a container, not a work item: it never appears in the frontier, is never claimed or assigned, and never carries `ready-for-agent`. It carries at most one stage label at a time — `needs-info` while a `D<n>` decision is open or a fact failed, `ready-for-planning` once the owner has approved a specific `D<n>` revision, and `ready-for-delivery` once planning (slicing, dependencies, coverage) has verified; see [readiness.md](readiness.md). These labels record that a stage boundary was reached; none of them starts the next stage, and the queue does not consume them. The parent may additionally carry non-state labels such as `rework`; stage swaps replace only the state label and leave the rest untouched. Decompose it into child issues of size `s` or `m`, then work the children through the normal path — inside this epic, only its own children with ordinary leaf readiness may take `ready-for-agent`. For epics with >2 implementation sub-issues (excluding the terminal `Acceptance / Holdout` child from the implementation count), use [../templates/epic-container.md](../templates/epic-container.md) to document a Mermaid `flowchart TD` DAG and wave table (Wave 0 shared contracts/hotspots + live-surface pre-flight → disjoint-`Scope` parallel leaves → seam owner → terminal `Acceptance / Holdout` child); native `blocked_by` links remain the scheduling source of truth, and the diagram visualizes them for humans and `skeptic`.

```bash
gh issue create --title "..." --body-file body.md --parent "$PARENT"
```

Where sub-issues are unavailable, add the children to a task list in the parent body and put `Part of #N` at the top of each child.

## Batching

The frontier gives you candidates; the batch rules in [execution-loop.md](execution-loop.md), step 3, turn them into a PR.

When two ready issues conflict, one of them is not ready. Do not resolve the conflict inside a batch; send the pair back to triage with the question.

## Failure modes

- Using the issue number as `issue_id`: the mutation fails or links the wrong issue. Use the database id from `gh api ... --jq .id`.
- Reading only the edge and not the blocker's state: a closed blocker still looks like a block and the issue never starts.
- Duplicating blockers in the body and in the dependencies graph: the graph wins and the body line goes stale.
- Claiming a whole parent issue: nobody can tell which child is in progress.
- Widening the candidate label to `ready-for-*`: `ready-for-planning` / `ready-for-delivery` parents enter the queue as if they were executable tasks.
- Stripping `rework` (or other non-state labels) while swapping a parent's stage label: the swap replaces only the state label.
- Taking another epic's free child into this epic's candidate list: intersect the frontier with this parent's sub-issues.
- Treating a blocked issue as not ready: it may be perfectly ready and simply not startable. Readiness is about facts, not scheduling.
