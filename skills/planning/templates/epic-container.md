## Epic Contract

Append this to the approved decision. Reference the original text; the owner does not sign a second contract. For legacy epics keep the existing contract and IDs.

- **Approved revision:** <revision and link to the owner's answer>
- **Locked decisions:** <L1…Ln point to approved outcomes, constraints, exclusions and methodology. Children inherit these IDs.>
- **Seam risks & notes:** <free prose on cross-subtask invariants, shared hotspots, and hazards leaves must respect>
- **Epic Acceptance (live holdout scenarios):** 3-5 concrete real-surface scenarios
  - `<scenario>` → `<expected observable outcome>`
  - `<scenario>` → `<expected observable outcome>`
  - Plausible false-green: `<scenario that looks green while the promise is broken>` → `<observable that exposes it>`
  - Reserved holdout: <custodian or private location reference only — actual inputs stay outside the parent and leaf briefs and are handed directly to the terminal verifier>
- **Rollout & acceptance mode:** <PR shape: per-subtask PRs, or one assembled epic branch> · <objective closure delegated on a complete Acceptance Pack, or default: evidence delivered, owner accepts>

## Engineering plan

- **BASE_SHA:** `<sha>`
- **Lead decisions:** <choices, reasons and evidence at path:line>
- **Integration:** <order and seam owner>
- **Status:** <incomplete, or verified after checking saved children, links and coverage>

| Commitment (`L#` / `D<n>` ref) | Child issue or proven existing behavior | Check on assembled result |
|---|---|---|
| `L1: <commitment>` | `#<n>` or `none — proven at path/to/file:line@<BASE_SHA>` | `<scenario ID from Epic Acceptance>` |
| `constraint: <commitment>` | `#<n>` or `none — proven at path/to/file:line@<BASE_SHA>` | `<scenario ID from Epic Acceptance>` |

**Flow & seams** (optional, for multi-module or stateful epics — data/event flow and where key seams/races live; delete for single-module epics):

```mermaid
flowchart LR
  A["Entry / UI"] --> B["API / command"]
  B --> C["Domain core"]
  C --> D["Store / queue"]
  D --> E["Worker / renderer"]
  E --> F["Output surface"]
  C -. "seam: invariant + ordering" .-> D
  D -. "seam: race on concurrent writes" .-> E
```

## Execution DAG

Native GitHub `blocked_by` dependencies are the scheduling source of truth. This diagram captures the planned wave grouping at planning time; live progress, colors and active workers are updated in-place in the pinned status comment (`skills/delivery/scripts/epic_status.py`) rather than by hand-editing this body.

```mermaid
flowchart TD
  subgraph Wave0["Wave 0 — Foundation & Pre-flight"]
    W0["#100 shared contracts + live-surface pre-flight (serial)"]
  end
  subgraph Wave1["Wave 1..K — Disjoint Leaves"]
    W1A["#101 Leaf A (wt-1)"]
    W1B["#102 Leaf B (wt-2)"]
  end
  subgraph WaveLast["Wave Last — Convergence & Holdout"]
    WL["#103 seam convergence (serial)"]
    AH["#104 Acceptance / Holdout (terminal, fresh observe-only sidekick)"]
  end

  W0 --> W1A
  W0 --> W1B
  W1A --> WL
  W1B --> WL
  WL --> AH
```

| Wave | Issues | Mode | Shared hotspots / Seam |
|---|---|---|---|
| Wave 0 | `#100` | serial | `<shared types, schemas, router, migrations>` + live-surface pre-flight |
| Wave 1..K | `#101`, `#102` | parallel (disjoint `Scope`) | none |
| Wave Last | `#103`, `#104` | serial | seam convergence, then terminal `Acceptance / Holdout` child |

## Sub-issues

- [ ] `#100` Wave 0: `<title>` — shared contracts + live-surface pre-flight
- [ ] `#101` Wave 1: `<title>`
- [ ] `#102` Wave 1: `<title>`
- [ ] `#103` Wave Last: `<title>` — seam convergence
- [ ] `#104` Wave Last: Acceptance / Holdout — terminal live holdout

## Acceptance Pack

Filled by the terminal `Acceptance / Holdout` child once on the assembled post-review-fix build (one row per scenario from **Epic Acceptance** above). Status: `pass | fail | blocked`. Evidence links point to screenshots, captures, or outputs.

| Scenario | Build SHA & surface | Expected vs actual | Status | Evidence |
|---|---|---|---|---|
| `<scenario>` → `<expected observable outcome>` | `<build SHA> on <device / stand / emulator>` | `<expected> vs <actual>` | `<pass \| fail \| blocked>` | `<link to screenshot / capture / output>` |
| Plausible false-green: `<scenario>` → `<observable that exposes it>` | `<build SHA> on <live surface>` | `<expected> vs <actual>` | `<pass \| fail \| blocked>` | `<link to screenshot / capture / output>` |
