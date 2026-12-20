# From observation to executable issue

Use the project's Workflow: decision owner, base ref, label mappings, risk table, check command and optional GitHub Project. Without a Workflow use the user, `origin/HEAD` and the role names below. Ask for a missing value only if you need it. Never guess a missing label. Block only its transition.

## Capture and triage

For deferred work, use the [capture template](../templates/issue-capture.md). Record the observation, where it happened and the reporter's words. Keep hypotheses out of the facts. No acceptance criteria, sizing or invented decisions at capture.

- `needs-triage`: recorded, not verified. Triage each entry once. Regressions against a known contract, crashes, flakes and layout defects usually need verification, not a product decision.
- `needs-info`: a fact failed or the owner must decide. Ask one concrete question with options and a recommendation when scope, visible behavior, a protected invariant or a reversal of a prior choice is unresolved. A new product direction calls for Discovery, not a string of ticket questions.
- `wontfix`: close with the reason. `rework` is an independent marker for a redo, revert or post-merge hotfix.

Keep one state role, preserving markers and unrelated labels. A board column is a view, not readiness or acceptance. Use GitHub Projects only when configured. External PR triage is opt-in; internal PRs are not triage items.

## Verify before labeling

Fetch the base and pin it with `git rev-parse --verify <base>^{commit}`. Check facts in that snapshot, not an uncommitted checkout: `git show <sha>:<path>`. Correct mistaken observations when the request still stands. If the result is already available or the correction changes the request, report the finding and resolve the decision first.

Fill the [executable brief](../templates/issue-ready.md). A lead sets boundaries, traps and cases; scouts supply evidence. Check four things:

1. **Facts.** Record `BASE_SHA` in Context. Cite each fact as `path:line` there, including patterns to copy, affected callers and conflicting tests.
2. **Behavior.** Each `R<n>` has a literal input → expected case at a runtime seam, including failure modes. State removals, traps, authorized paths and a focused Check. Follow the `brief` contract. For UI choices include an approved reference, relevant design rules and observable edge states. An existing layout regression needs no new prototype.
3. **Authority.** Quote the owner's exact answer and its revision or state why no decision is needed. Link durable decisions to their ADR. Distinguish derived technical choices from owner decisions.
4. **Risk.** Estimate from the project's table and record matching paths. Follow `pr-risk` when installed. Set [size](estimation.md) on executable work, never on a container.

Run `hd validate <body-file>` when available. It checks structure, not truth. Otherwise check the template and every requirement-to-case pair by hand. Only on explicit owner request, run one [spec audit](spec-review.md) over the set before labeling; resolve High findings.

A verified executable task gets `ready-for-agent`, even if another task blocks its start. For human-only work use `ready-for-human` with the reason. Neither grants authority to execute, merge or deploy. Parent stage labels belong only to containers.

[Sources and adaptations](sources.md)
