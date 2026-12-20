# Plan one epic

Inventory the saved children, decisions and edges before writing. Reuse an existing child by its parent, purpose and requirement IDs. If a link is missing, repair the link rather than creating another issue. Keep unrelated work and other authors' edits intact.

## Slice by observable result

Each implementation child delivers something independently checkable. Keep coupled changes together. Assign shared files and interfaces to one owner before parallel work. For a stateful handoff include a negative or cross-boundary integration test.

For one or two implementation tasks, record dependencies, integration order and a final live check without wave ceremony. For more than two, use the [epic container](../templates/epic-container.md):

1. **Wave 0** owns shared contracts and hotspots. Probe the actual device, API, artifact or isolated stand needed for final acceptance. Check access and isolation before releasing dependent work. Never assume permission to create remote test resources.
2. **Parallel leaves** have disjoint paths and independent behavior. Each inherits the relevant locked decisions by ID.
3. **Convergence** has a named owner for integration and failures across seams.
4. **Acceptance / Holdout** is a terminal observation task, excluded from the implementation count. A fresh verifier gets the assembled build and reserved input directly. Keep that input out of public briefs.

Choose individual PRs or, for a small indivisible epic, one integrated branch and PR under the project's review policy. Record the choice, checks, test surface and who can accept. Default to the owner unless objective closure was explicitly delegated.

## Save the graph

Use native GitHub sub-issues and dependencies. For a new child and a new edge, respectively:

```bash
gh issue create --title "$TITLE" --body-file "$BODY" --parent "$PARENT"
repo=$(gh repo view --json nameWithOwner -q .nameWithOwner)
id=$(gh api "repos/$repo/issues/$BLOCKER" --jq .id)
gh api --method POST "repos/$repo/issues/$BLOCKED/dependencies/blocked_by" -F issue_id="$id"
```

The dependency takes the blocker's **database ID**, not its issue number or node ID. Read back parent membership and the actual edges, not just their counts. Reflect the graph in the plan. If the tracker lacks these features, use a parent task list, reciprocal `Part of #N` links and explicit `Blocked by: #N` lines. A failed API write is not a reason to switch to the fallback.

Check saved child bodies before applying readiness. Keep the parent unassigned and out of the execution queue. A repeat run must converge on the same set of children.
