# Planning — prepare the epic and stop

Entrance: «Подготовь эпик из #N» in a fresh session. The input is the issue number and project access — nothing from a prior chat. The output is a parent whose engineering plan, executable children, and coverage are verified, swapped to `ready-for-delivery`, and nothing else: no implementation, no commits or PRs, no delivery start. The owner approved the product result in Discovery; the owner does not approve the slicing. This stage applies to a parent carrying an approved `D<n>` revision. Existing ready tasks and epics keep their previous route and are not re-registered (see `readiness.md`); a legacy epic container without a `D<n>` plans against its `L#` commitments instead — never invent or backfill a `D<n>` for it.

One issue holds the whole record: the `D<n>` section stays verbatim beside the engineering plan, coverage map, DAG, status, and Acceptance Pack (see [../templates/epic-container.md](../templates/epic-container.md)). Stage labels record that a boundary was reached; a label is a signal, not the decision it points at, and never starts a stage by itself.

## 1. Reconcile the revision, the decision, and the current text

Before slicing, establish what was actually agreed:

- Fetch the parent as it stands: body, labels, actual sub-issues, native `blocked_by` summaries, and the decision record (verbatim owner quote and the revision it approves). Re-read immediately before any write, so a concurrent edit is reconciled, never overwritten.
- Compare the current `D<n>` text against the revision the verbatim decision approves. The `ready-for-planning` label asserts approval; it does not replace the quote. A label swap without a recorded verbatim decision for that revision proves nothing.
- Confirm no later `D<n>` supersedes the approved one unanswered. If the approved `D1` is followed by an active `D2` with no owner answer, or the quote is missing, paraphrased, or is only the agent's recommendation, that is a conflict — not readiness.
- On conflict: do not rewrite `D<n>`, existing links, or anyone else's edits. Set the parent to `needs-info`, ask the one exact question (which revision stands, with the competing texts cited and a recommendation), and stop. No `ready-for-delivery`, no new ready children.
- A stage label missing from the tracker blocks only its transition: report the missing role by name and stop that transition. Never invent a label string (see `readiness.md`).

Re-entry is reconciliation, not a restart. Inventory the actual children, links, and labels first; match each intended child from the saved plan (title and requirement IDs) against the existing sub-issues, and reuse what is there. A missing link gets the link, not a duplicate child. A child whose technical representation drifted is repaired in place, preserving the agreed promise — never a sibling copy, never a re-signed `D<n>`.

## 2. Check the base, choose the engineering, slice the children

- Pin the base (`git fetch`, record `BASE_SHA` in the parent's engineering plan and in every child's `Context`), and verify each factual claim at that SHA as `path:line` — the procedure in `readiness.md` step 2, not the working tree.
- If a commitment already holds at `BASE_SHA`, it needs no child: the coverage map cites the proven behavior as `path:line@BASE_SHA` plus its check on the assembled result. Never duplicate work the base already does.
- Technical choices inside the agreed bounds are the lead's: pick them, and record each significant one with its reason in the engineering plan as a lead decision — never attributed to the owner. A choice that changes the promised result, breaks a constraint, or adds a product obligation is not an engineering choice; it goes to §3's question path.
- Each executable child carries the brief format of [../templates/issue-ready.md](../templates/issue-ready.md) (`Goal` through `Check`): `BASE_SHA` and `path:line` facts in `Context`, literal `Acceptance` cases with `Seam:` and one line per `R<n>`, expected risk via `.github/risk-tiers.yml` paths, size `xs`/`s`/`m` (split anything larger). When `hd` is installed, the final body passes `hd validate` before labeling; without it, check by hand that every `R<n>` has its own Acceptance line (see `readiness.md` step 3). Readiness is per child: a blocked child may still be ready.
- Link children natively: sub-issues under the parent and `blocked_by` edges by database id (commands in [dependencies-and-frontier.md](dependencies-and-frontier.md)). The parent's Mermaid DAG visualizes those edges; the native links are the scheduling source of truth. The parent itself is never assigned, never queued, and never takes `ready-for-agent`.
- Waves follow [parallel-waves.md](parallel-waves.md): for epics with >2 implementation sub-issues (excluding the terminal `Acceptance / Holdout` child), a serial Wave 0 (shared contracts/hotspots + live-surface pre-flight), disjoint-`Scope` parallel Wave 1..K leaves, then Wave Last (seam owner, then the terminal `Acceptance / Holdout` child). Smaller work keeps plain children with the same coverage and integration records, without wave ceremony.
- Record in the parent, beside `D<n>`: the engineering choices, the PR shape and integration order (wave transitions and who seam-owns convergence), and final acceptance (the `Acceptance Pack` scenarios and the terminal child that fills it). Verification, integration, and pre-flight work are commitments like any other — each gets a child or a proven-behavior citation.

## 3. Two-way coverage, checked by the lead before handoff

Mandatory, and owned by the lead — not a new review round. The `skeptic` in [spec-review.md](spec-review.md) runs only when the owner explicitly asks for one.

Forward: every commitment — each outcome and each constraint, `L#`/`D<n>` ref included — appears in the coverage map as

`commitment → child issue, or proven existing behavior (path:line@BASE_SHA) → observable check on the assembled result`

The check names a scenario from the contract, not a unit test or a closed-child count: a constraint like «без оператора» becomes a checkable scenario, never prose. Reverse: every child, and every element of every child, traces back to a commitment. An element with no commitment behind it is unagreed scope — remove it (a subscription nobody agreed to does not survive this pass). If removing it breaks the promise, or keeping it is what the promise needs, the question is no longer engineering: pause the dependent part, set `needs-info`, and return only the changed question with facts, options, and a recommendation.

Gaps inside the agreed bounds the lead fixes here — restore the missing child, delete the extra scope, repair a stale fact — and records each significant fix with its reason. No owner re-approval of the slicing, and no readiness until both directions close.

## 4. Save, re-read, then swap the label

Readiness is declared from the saved record, in this order:

1. Write the engineering plan, coverage map, DAG/waves, and sub-issue list into the parent beside the unchanged `D<n>`; create or reuse the children; write the native links; label each child `ready-for-agent` only when its own readiness holds.
2. Re-fetch and re-read the saved parent body, labels, actual sub-issues, and `blocked_by` summaries. Verify: the saved `D<n>` is unchanged; the diagram matches the native edges; every coverage row resolves to a real child or a real citation; there are no duplicate children; the parent carries no `ready-for-agent` and is unassigned. Mark the plan verified in the parent body (`Planning status` in the container) from this re-read, not from the draft.
3. Only when every check passes, replace `ready-for-planning` with `ready-for-delivery` on the parent — the only status label, swapped alone; `rework` and other non-state labels stay, and ready children keep `ready-for-agent`.
4. Any failed or torn write — a link that did not land, a body that saved partially, a child that fails validation — means readiness is **not** declared: no label swap, the parent stays `ready-for-planning`, and the journal records the incomplete step. Re-running «Подготовь эпик из #N» resumes from §1's inventory and reuses the existing children and links; it never re-signs `D<n>` and never opens a PR.
5. Stop. Planning ends with the verified plan visible in the parent and exactly one stage label on it. Implementation, PRs, and delivery wait for the owner's separate instruction.

## Failure modes

- Treating the `ready-for-planning` label as the approval, without the verbatim quote for the current revision.
- Rewriting `D<n>` to fit the slicing, or presenting a lead's engineering choice as the owner's words.
- Planning against the working tree, or citing facts without `path:line@BASE_SHA`.
- Creating a child for behavior the base already proves, or a second copy of a child a partial run already created.
- Body-text `Blocked by:` lines instead of native `blocked_by` edges, leaving the graph only documented, not enforced.
- Asking the owner to approve the slicing, or adding a mandatory external audit the contract does not require.
- Declaring readiness — or swapping the label — before the saved body and graph are re-read; a green local check on drafts is not coverage.
- Continuing into implementation or opening a PR from the planning session.
