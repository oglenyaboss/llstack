## Epic Contract

One screen the owner signs. Use this container for epics with >2 implementation sub-issues (the terminal `Acceptance / Holdout` child is excluded from the implementation count). Children inherit the `L#` IDs below and keep their executable brief-aligned sections; the owner signs this contract, not each child brief. Child issues close when their PR merges; this parent epic stays open until all waves are integrated and final acceptance completes.

- **Goal:** <one sentence: the user-visible or system-wide outcome of the epic>
- **Non-goals:** <what this epic deliberately leaves out>
- **Locked decisions:** `L1..Ln` verbatim owner choices, including claim and methodology — `L1: <owner's words>`, `L2: <owner's words>`
- **Seam risks & notes:** <free prose on cross-subtask invariants, shared hotspots, and hazards leaves must respect>
- **Epic Acceptance (live holdout scenarios):** 3-5 concrete real-surface scenarios
  - `<scenario>` → `<expected observable outcome>`
  - `<scenario>` → `<expected observable outcome>`
  - Plausible false-green: `<scenario that looks green while the promise is broken>` → `<observable that exposes it>`
  - Reserved holdout: <custodian or private location reference only — actual inputs stay outside the parent and leaf briefs and are handed directly to the terminal verifier>
- **Rollout & acceptance mode:** <PR shape: per-subtask PRs, or one assembled epic branch> · <objective closure delegated on a complete Acceptance Pack, or default: evidence delivered, owner accepts>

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

Native GitHub `blocked_by` dependencies are the scheduling source of truth. This diagram visualizes those edges and the wave grouping for human inspection and skeptic review.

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
