Goal: <one sentence: the user-visible or system-wide outcome of the epic>

## Execution DAG

Native GitHub `blocked_by` dependencies are the scheduling source of truth. This diagram visualizes those edges and the wave grouping for human inspection and skeptic review.

```mermaid
flowchart TD
  W0["#100 Wave 0: shared contract & hotspots (serial)"]
  W1A["#101 Leaf A (wt-1)"]
  W1B["#102 Leaf B (wt-2)"]
  W2["#103 Integration & seam tests (serial)"]

  W0 --> W1A
  W0 --> W1B
  W1A --> W2
  W1B --> W2
```

| Wave | Issues | Mode | Shared hotspots / Seam |
|---|---|---|---|
| Wave 0 | `#100` | serial | `<shared types, schemas, router, migrations>` |
| Wave 1 | `#101`, `#102` | parallel (`N=2`, disjoint `Scope`) | none |
| Wave 2 | `#103` | serial (seam owner) | `<cross-module integration test>` |

## Sub-issues

- [ ] `#100` Wave 0: `<title>`
- [ ] `#101` Wave 1: `<title>`
- [ ] `#102` Wave 1: `<title>`
- [ ] `#103` Wave 2: `<title>`

## Acceptance (epic-level)

- Seam: `<end-to-end flow across the sub-issues>`
- `<concrete input or scenario>` → `<expected observable outcome>`
- Rollout shape: `<per-subtask PRs into epic/<name> or main, OR single assembled epic branch (small indivisible epic <= 3-5K LOC)>`
