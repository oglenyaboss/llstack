# Capture and readiness

Two steps, deliberately separate. Capture records what someone saw. Readiness establishes what is true.

## Capture

Fast, on the way past the problem. The body holds the observation, the location, and the reporter's words. Nothing else — except that a decision ticket (below) also carries the question with options and a recommendation.

A claim written at capture is a hypothesis. It has not been checked, and the readiness pass may delete it.

### When a decision is required

A decision ticket exists when any one of these holds:

- The change has more than one reasonable behavior the user would see: what appears, what hides, what a message says, which default wins.
- It touches an invariant or a gate the project treats as fixed.
- It reverses or contradicts behavior someone chose on purpose.
- The scope is the question: whether to do it at all, or how far to take it.
- The correct fix cannot be derived from the code and the issue.

Everything else is a batch ticket: a regression against described behavior, a crash, a layout defect, a flake, a CI or dependency fix, a mismatch between code and a written contract.

A batch ticket still needs readiness. It just does not need an owner decision.

### Which label

- No decision needed: `needs-triage`.
- Decision needed: `needs-info`, with the question in the body.

`ready-for-agent` is never applied at capture.

## Readiness

Four conditions. All four, at one commit.

### 1. Pin the commit

```bash
git fetch --prune origin
BASE=origin/HEAD   # or the base branch from the Workflow section
BASE_SHA=$(git rev-parse --short "$BASE")
```

Record `BASE_SHA` in the issue body. Every fact below is checked at that SHA, and a reader can tell how stale the check is. When the base moves during execution, re-check only the facts the diff touches, and record the new SHA.

### 2. Verify every factual claim

Work through the body sentence by sentence. A fact is a claim about the code: current behavior, where something lives, what a config value is, whether a test exists, who calls what.

For each one:

```bash
git show "$BASE_SHA:path/to/file" | sed -n '40,60p'
```

Write the result as `path:line` plus the SHA. A claim with no citation is not verified, and a claim checked against the working tree instead of the SHA is not verified either, because the tree may hold uncommitted edits.

If a claim fails:

- It was the reporter's hypothesis and the ask still stands: correct the body, say what is actually true, and continue.
- It changes what should be done, or the code already implements the request: comment with the finding and set `needs-info`, so the owner decides whether the issue still exists.

### 3. Brief-aligned spec (`Goal` through `Check`)

A `ready-for-agent` issue uses the same brief-aligned sections as an executable worker brief; the `brief` skill (`skills/brief/SKILL.md`) is the single source of truth for their format and rules, and [../templates/issue-ready.md](../templates/issue-ready.md) carries the issue-side layout. Two issue-side invariants stay here regardless of brief format: `Context` records the pinned SHA, patterns to copy, and conflicting tests, and `Acceptance` carries `Seam:` plus one concrete runtime `input → expected` line per `R`.

Scouts return verified code facts (`path:line`) only; the lead defines task boundaries, `Traps`, and `Acceptance`.

Capture design decisions, traps, and literal acceptance cases here at planning time so execution does not re-invent them. Use `nothing` for `Removes` and `none — <reason>` for `Traps` when nothing applies. Put each requirement ID and its `input → expected` on the same line; a heading above a list of cases does not count.

Mechanical enforcement of the brief sections runs in `hd`: when installed, write the final issue body to a file and run `hd validate <file>` before labeling (same worker-brief gate as `hd ask`; it executes nothing from the brief). Without `hd`, check by hand that every `R<n>:` in `Requirements:` has its own Acceptance line.

Not acceptance cases: "refactor the module", "make it robust", "add tests". Those are means, not outcomes.

For UI tickets: distinguish a new user-visible layout or interaction choice (needs an owner-approved visual reference — preferably the shipping `View` rendered on a dev mock host with real primitives, or a disposable sketch before primitives exist) from a regression or contract fix (e.g., lost padding, broken alignment), which needs no prototype. Point `Context` at the project's UI contract (`AGENTS.md` UI section or `DESIGN.md`), canonical primitives, and style check rather than restating token values. Include in `Acceptance` only the rendered edge states applicable to the change, per [../../herdr-delegate/references/ui.md](../../herdr-delegate/references/ui.md), which is the single source of truth for UI verification. When IA is uncertain, first explore with the proposal-only `designer` in a non-primary worktree and hand the owner-accepted reference to a clean gated worker on the base branch (see [../../herdr-delegate/references/ui.md](../../herdr-delegate/references/ui.md)).

Template: [../templates/issue-ready.md](../templates/issue-ready.md).

### Epic research & brainstorm

Before brainstorming an epic with the owner, exhaust every obtainable source:

- `scout`: repo and config facts (code, config values, existing patterns, live verification surface).
- `researcher`: external APIs and platform limits, plus 2–3 strong approaches / domain **best practices & approaches** and the hidden traps in the initial framing — searching for options and traps, not just confirming the owner's first idea.
- Run a live-surface probe: try the specific device, stand, emulator, or artifact acceptance needs. When a tool or device is missing, research practical alternatives first and probe those before asking the owner.

Mark unknown checkable facts `unverified/blocked` in the parent — carry them as a Wave 0 pre-flight or a named follow-up probe. Bring the owner a ready synthesis plus only the uncheckable product, UX, methodology, and taste forks.

Challenge weak or over-complex framing directly, with concrete arguments and evidence. Present each genuine fork as a compact trade-off table (`Option | Upside | Cost / risk`) including a simpler/alternative option, a clear recommendation, and a switch condition. When the owner overrides the recommendation, state the concrete cost or risk once, then lock their choice verbatim without looping.

Record the settled 1-screen Epic Contract in the parent per [../templates/epic-container.md](../templates/epic-container.md): the owner signs the contract, not each child brief. Children inherit the `L#` IDs and keep executable nine-section briefs. The contract includes the Wave 0 live-surface pre-flight and the terminal `Acceptance / Holdout` child.

### 4. Owner decision

Only for a decision ticket. Copy the owner's answer verbatim into the decision section. Paraphrase is how a decision gets lost. When the decision constrains future behavior, record an ADR next to it and link the path.

An issue with a decision section that says "probably X" or holds the agent's recommendation is not ready. Set `needs-info` and ask.

### Risk and size

Estimate the expected risk tier by matching the paths the change will touch against `.github/risk-tiers.yml`, using the classifier rule owned by `pr-risk` (see [../../pr-risk/SKILL.md](../../pr-risk/SKILL.md) and [../../pr-risk/references/review-policy.md](../../pr-risk/references/review-policy.md)): a path matching both `high` and `low` is medium — `High + Low = Medium` — a path matching only `high` is high, only `low` is low, anything else is medium, and the change takes the highest tier among its paths. Record the tier and the paths that produced it. The diff decides the actual tier at PR time; what an escalation does to the merge is the policy's call, not the issue author's.

Size goes in as `xs`, `s`, or `m`. Anything larger is split before it is marked ready. For epics with >2 implementation sub-issues (excluding the terminal `Acceptance / Holdout` child from the implementation count), group shared contracts and hotspot files plus the live-surface pre-flight into a serial Wave 0 ticket, keep parallel Wave 1..K leaves disjoint in `Scope` and semantics, assign an explicit seam owner for cross-module convergence, and end with the terminal `Acceptance / Holdout` child; record the resulting Mermaid DAG in the parent container per [../templates/epic-container.md](../templates/epic-container.md).

### Apply

Only when the owner explicitly requests a spec `skeptic`, run one static batch audit over the candidate set (including epics) before applying `ready-for-agent`: see [spec-review.md](spec-review.md). No tier requires it by default.

Set `ready-for-agent` only when all four conditions hold:

- the SHA is recorded and every fact cites it;
- the nine brief sections from [../templates/issue-ready.md](../templates/issue-ready.md) are filled (`Seam`, `Traps`, `Removes`, literal `Acceptance` cases, `Scope`, `Check`), and when `hd` is installed the final body passes `hd validate <file>`;
- the decision is verbatim, or marked not required;
- risk and size are set, and when a skeptic was requested, any High spec-review findings are resolved (or routed to `needs-info`).

A decision ticket moves to `ready-for-agent` only after the owner's words are in the body. An agent's recommendation, however good, is not a decision.

## The mapping

Each state role is the label of the same name, unless the Workflow section maps it to another string. `rework` is a marker, not a state role:

| Role | Applied when |
|---|---|
| `needs-triage` | Captured, not evaluated |
| `needs-info` | Waiting on a decision, or a fact failed |
| `ready-for-agent` | All four conditions hold |
| `ready-for-human` | Same, plus a reason an agent cannot do it |
| `wontfix` | Closed with a reason |
| `rework` | Marker, not a state: redone, reverted, or hotfixed after merge (extra label; coexists with the issue/PR's state) |

When a role's label does not exist in the tracker, report it and stop. Do not invent a label string, and do not fall back to a similar one.

## Pull requests as requests

Off by default. If the Workflow section turns it on, external PRs use the same roles, with `gh pr` in place of `gh issue`. Internal PRs from the repo's own branches are not triage items.

## Permission

Readiness is not authorization. A `ready-for-agent` label does not grant a push to a protected branch, a merge, a deploy, or access to production data. Those come from the repo's permissions and the review policy, and nothing in the issue body changes them.
