# Spec review (skeptic on owner request)

An independent skeptic audits drafted specs before they receive `ready-for-agent` when the owner explicitly asks for one. The lead drafted the specs under high context pressure; the skeptic reads them fresh and tries to disprove that they are implementable as written.

The `skeptic` slot is **not built in**: `hd` ships only the builtin slots (`sidekick`, `worker`, `scout`, `reviewer`, `researcher`), so a project must configure a `skeptic` slot with an explicit reviewer role on a strong model before spawning it — a different model family is optional but never a substitute for that configuration. This spec-review `skeptic` is also not the optional strong post-Verify reviewer in the `pr-risk` policy: spec review happens at readiness, on owner request only, and earns no review credit.

## When to run

- **Owner request only:** run a static pass before applying `ready-for-agent` only when the owner explicitly asks for a spec `skeptic`, after the lead has verified facts at `BASE_SHA` and filled `Goal` through `Check`. No tier, including Medium, High, or epics, requires it by default.
- **Batch by default when requested:** when preparing several issues or an epic's children, run **one** skeptic call over the whole set instead of spawning one agent per ticket. A single batch pass also catches cross-ticket seams and ordering bugs.

## Guardrails (keep it cheap and fast)

- **Static / spec-only:** read the issues and cited repo files at `BASE_SHA` only. Write no temporary tests, run no compilers, test suites, or repo gates, and make no repo or GitHub mutations.
- **One pass at readiness:** when requested, run once when moving drafted specs to `ready-for-agent`, not separately on rough notes and again on ready drafts.
- **Re-check cap:** if the skeptic reports **High** findings, fix the specs (or move decision gaps to `needs-info`) and run at most **one** short follow-up in the same skeptic session to verify the High findings closed. Fix Medium/Low findings directly without a second pass.

## Five audit axes

Every spec-review brief asks the skeptic to disprove the set along five axes:

1. **Code reality at `BASE_SHA`:** factual claims, line citations, schemas, configs, or infra assumptions that contradict the pinned commit.
2. **Cross-ticket seams, DAG waves, and runtime hazards:** missing ownership between children, dependency cycles, lifetimes, concurrency/restart races, broken handoffs across PRs, and — for multi-wave epics — overlapping `Scope` or hidden semantic coupling between parallel siblings, missing seam owner, or drift between the epic container's Mermaid DAG and native `blocked_by` edges.
3. **Hidden owner decisions:** user-visible behaviors, product policies, or defaults silently invented by the author where a worker would have to guess (these belong in `needs-info`).
4. **Leaky `Acceptance`:** cases that do not prove a Requirement, allow a tautological/fake pass, or omit a failure mode named in `Traps`.
5. **Risk tier and `Scope`:** wrong expected risk tier against `.github/risk-tiers.yml`, missing files in `Scope`, or a ticket larger than `m` that needs a split.

## Brief template

Export the drafted issue bodies (and native sub-issue / blocked-by links for an epic) to `/tmp/<run>/issues/`, spawn the skeptic in a clean checkout or detached worktree at `BASE_SHA` (`hd spawn sk-spec skeptic --cwd <dir>`), and send a brief in this shape:

```markdown
Goal: Independently disprove that each drafted issue below is ready for an autonomous worker at `BASE_SHA` `<sha>` (or honestly blocked on `needs-info`).

Context:
- Repo checkout at pinned `BASE_SHA` `<sha>`. Read-only static audit: write no temporary test overlays, run no build/test commands, and make no git or GitHub mutations.
- Drafted issues to audit: `<list of /tmp/<run>/issues/*.md or *.json paths>`
- Risk table: `.github/risk-tiers.yml`
- Relevant architecture/ADR docs: `<paths>`

Audit axes:
1. Contradictions with the codebase or infra at `<sha>` (cite `path:line` verbatim).
2. Unclosed cross-ticket seams, lifetimes, restart/concurrency races, dependency errors, or parallel-wave flaws (sibling `Scope`/semantic overlap, missing seam owner, Mermaid DAG ↔ `blocked_by` mismatch).
3. Unstated owner decisions hidden inside `ready-for-agent` candidates (flag for `needs-info`).
4. `Acceptance` gaps: cases that fail to prove an `R` or allow a fake pass.
5. Wrong expected risk tier, incomplete `Scope`, or size > `m` needing a split.

Output:
- Write to `OUTPUT_FILE`: per-issue disposition (`ready-for-agent` / `needs-triage` / `needs-info`), followed by verified findings ranked High / Medium / Low with `path:line` citations and exact failure scenarios.
```

When requested, done when every High finding is either fixed in the issue body (and verified in at most one follow-up) or moved to `needs-info` with the owner's question, and Medium/Low findings are resolved before applying `ready-for-agent`.
