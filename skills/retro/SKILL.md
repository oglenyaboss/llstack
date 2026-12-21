---
name: retro
description: "Conduct a retrospective on coding sessions, check past retro outcomes, and log decisions."
disable-model-invocation: true
---

The user has asked for a **retrospective**. You are diagnosing friction in coding sessions and suggesting minimal, durable improvements to the project, workflow, or agent harness.

## Modes

- **Targeted / single-session mode** (default): one session, or one named problem. Follow the steps below.
- **Systemic / periodic mode**: `/retro --week`, or `/retro --since <window>` for another window. Follow [references/systemic-retro.md](references/systemic-retro.md) instead of the steps below: it collects telemetry across repos over the window with `scripts/collect.py`, reconstructs findings from a redacted evidence packet, and writes a weekly report. Make no repo, skill, or rule edits before explicit owner approval.

The retro log lives at `${XDG_DATA_HOME:-$HOME/.local/share}/llstack/retro-log.jsonl`. When that path differs from the legacy `~/.local/share/llstack/retro-log.jsonl`, read the legacy file too and treat both as history; append only to the current path.

## Steps (targeted / single-session mode)

1. Read the `writing-for-agents` skill for the writing style guide.

2. Check prior retro history in `${XDG_DATA_HOME:-$HOME/.local/share}/llstack/retro-log.jsonl` (and the legacy `~/.local/share/llstack/retro-log.jsonl` when it is a different file) for entries matching the target repo and `llstack`:
   - Skip sessions already recorded in `sessions` unless the user asks to revisit them.
   - Check whether past `applied` items held in the new session or regressed.
   - Respect past `rejected` items and their `reason` rather than re-proposing them unless new evidence changes the call.

3. Read the primary sources for the session the user specifies (defaulting to the current session). Inspect lead reasoning, decisions, user corrections, and brief-vs-worker fault attribution yourself from targeted slices of the session logs; delegate only mechanical repo/config audits (scripts, CI, hooks, docs inventory) to a scout.
   - For a target that used `hd`, also read its slice of `${XDG_CACHE_HOME:-$HOME/.cache}/herdr-delegate/journal.jsonl` when present: `ask` gate signals plus `note`, `friction`, and `rejected` events. Match `project` against the target checkout and any worktree paths used in that session, even if those worktrees have since been removed, because `hd` records each checkout's Git toplevel as `project`. Repeated `rejected` kinds or clustered `friction` texts are friction evidence; they are not by themselves proof of a defect.

4. **Diagnose (Phase 1)** using the lenses in Reference (`Project` and `Workflow & harness`):
   - **Targeted retro** (the user named a specific problem): trace its root cause from the logs with concrete evidence and proceed directly to step 5; mention any major incidental findings in one line at the end.
   - **Open retro** (reviewing a session or batch): present a short severity-ordered list of diagnoses — each with `what happened`, concrete `evidence` (from the session or repo/config audit), and `root cause`, holding proposals for step 5. When findings are non-empty, stop and let the user pick which ones to address; otherwise skip to step 6.

5. **Propose (Phase 2)**: for each confirmed finding, choose the lightest layer that prevents recurrence:
   - one-off model slip → leave as is;
   - tooling bug or redundant instruction (no-op) → fix or delete it;
   - mechanical violation → deterministic check (linter, type check, test, hook, CI);
   - missing orientation or runtime truth → navigation pointer or read-only access;
   - workflow, delegation, latency, cost, or model-fit issue → adjust orchestration, brief/review loop, or model assignment;
   - genuine judgement call → reviewer rule (`CODING_STANDARDS.md`) or on-demand skill;
   - always-on `AGENTS.md` → last resort, reserved for invariants and pointers.

   Present proposals ordered by severity, separating environment/harness improvements (`llstack` or general workflow) from project-specific ones.

6. After the user settles what to apply, reject, or defer, append one compact JSON line to `${XDG_DATA_HOME:-$HOME/.local/share}/llstack/retro-log.jsonl` (creating parent directories if needed):

```json
{"date":"YYYY-MM-DDTHH:MM+ZZZZ","repo":"<repo>","models":["<model>"],"sessions":["<session-id>"],"findings":[{"what":"...","reason":"..."}],"applied":[{"what":"...","ref":"<commit|PR|path>"}],"rejected":[{"what":"...","reason":"..."}],"open":[{"what":"...","reason":"..."}]}
```

Done when the agreed changes (if any) are verified and the retro-log line is appended and valid JSON (`jq empty`).

## Reference

### Lenses: Project

- **Navigation**: how easy was it for the agent to find the right files? Are there hidden dependencies between files? Would a **navigation pointer** make it easier? _Use when_ the session took a long time to find a piece of information.
- **Automated checks**: are there automated checks that could catch errors the agent made? Linting, typing, tests, dead-code or complexity checks, filesystem linters? Read the repo's own check command first (`package.json`/build-tool `lint`/`check` scripts, CI workflow), so an unwired or silently broken check is the finding, not a reinvention. A repo with no **guardrail** (no pre-commit/pre-push hook and no CI job running its check command) is itself a finding. _Use when_ the agent made a mistake an automated check could have caught, or the repo has no guardrail at all.
- **Coding standards**: should the **reviewer agent** be given a new rule, or an existing rule removed or clarified? Classify the violation first: mechanical ones (fixed syntactic pattern, banned API, import shape, file-location rule) belong in Phase 2's deterministic check layer; reserve `CODING_STANDARDS.md` for genuine **judgement calls** no guardrail can replace. _Use when_ the reviewer agent failed to catch a mistake.
- **Global AGENTS.md**: should steering instructions move to coding standards or automated checks instead? _Use when_ `AGENTS.md` is large in the repo or global scope.
- **No-ops**: look for instructions in steering files that do not change behavior versus the model's default. _Use when_ steering files are large or redundant. Whether a surviving rule, gate, or model-specific patch still earns its place is the **Unhobbling & pruning** lens below — run it there, once, with journal evidence.
- **Information access**: look for missing read-only access to runtime truth (dev/prod logs, deploy status, third-party specs). _Use when_ a crucial fact was unavailable to the agent.

### Lenses: Workflow & harness

- **Orchestration & boundaries**: unnecessary confirmation stops, crossed boundaries (e.g. skipped review or unapproved deploys), brief/decomposition defects, serial execution where subtasks were independent, or heavy ceremony on trivial edits. _Use when_ the loop stalled, skipped a gate, or mis-scoped delegated work.
- **Latency, cost & model fit**: wall-clock waits, long sequential read/retry/tool loops, truncated bulk reads, context bloat or compaction/pricing cliffs, full-suite checks inside tight iteration loops, or a model poorly matched to its role. _Use when_ the session burned turns, wall-clock time, or tokens without proportional progress.
- **Tooling & environment**: bugs in harness scripts, wrappers, or hooks; missing local dependencies or config; duplicate CI/local checks. _Use when_ the toolchain itself caused friction or false failures.
- **Unhobbling & pruning**: check whether each rule, gate, or model-specific patch still catches the defect it was added for; remove or simplify any that stop catching defects or mainly add friction, using journal `rejected`/`friction` events and a check that the defect stays covered. _Use when_ a gate or steering rule keeps firing without preventing defects, or a fix for an old model-specific failure survives after the model changes.

### Implementation vs Review

All work goes through implementation and review. The implementation agent carries the highest **context pressure** (exploration, writing code, debugging). The review agent receives a diff with low context pressure, so coding standards belong with the reviewer rather than the implementation prompt.

### Files

- `CLAUDE.md`/`AGENTS.md`: always loaded into context; keep short and use mainly for invariants and **navigation pointers**.
- `CODING_STANDARDS.md`: read during review, not implementation; add navigation pointers to docs folders if it grows past ~1,000 lines.
- Docs: reference files reached by pointers; check existing docs before creating new ones.
- Skills: reusable workflows or user-invoked commands; follow `writing-for-agents`.
