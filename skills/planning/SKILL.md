---
name: planning
description: "Use to prepare an epic from an approved product decision, break work into GitHub issues, capture or triage a backlog, or make a task ready for execution."
---

# Planning

Turn an approved outcome into work another lead can execute from the issue number alone. Stop before implementation.

For **capture, triage or a single task**, use [issue readiness](references/readiness.md) and stop at the step requested. A request to decide which product to build belongs to `discovery`.

## Verify the handoff

For “Prepare the epic from #N”, read the project's Workflow and the actual issue, comments, edits, children and dependencies. Use the project's label names. A board column or `ready-for-planning` alone proves nothing.

Match the owner's verbatim answer to the approved Discovery revision and its scope. If the answer is missing, the text changed materially, or a later revision conflicts, mark `needs-info` and ask only which outcome stands, with your recommendation. Do not prepare ready children against a guess. Respect existing contracts on legacy epics without requiring a new revision.

## Build the plan

1. Walk the agreed scenarios to the end. Verify the base, choose the engineering approach and record significant choices with reasons as **lead decisions**. Keep the approved text intact.
2. Follow [epic planning](references/epics.md) to create or reconcile executable slices, dependencies, integration order and final verification. Apply [readiness](references/readiness.md) to each task.
3. Check both directions yourself, before assigning readiness:
   - **Every outcome and constraint** → a child requirement or proven behavior at `path:line@BASE_SHA` → an observable check on the assembled result.
   - **Every child requirement** → an approved outcome, constraint or necessary integration or verification step.

Restore missing work, remove unrelated scope and explain significant corrections. A reset email test cannot cover a promised sign-in. If the contract requires sign-in, add that check without asking. If it covers only the email, leave sign-in out. Escalate only a change to the agreement: pause the affected part and present the new fact, options and recommendation.

## Publish and stop

Re-read before writing to preserve concurrent edits. Save the engineering section beside the decision in the same issue. Re-fetch the saved graph, child readiness and coverage. Confirm the approved revision is unchanged. Record verification in the parent and only then replace `ready-for-planning` with `ready-for-delivery`. Preserve unrelated labels. A failed write leaves the plan incomplete: record the gap and reconcile on retry.

Return the parent number, first runnable work and any blockers. The owner does not approve the slicing. No implementation, commits, PRs or handoff to workers until a separate execution request.
