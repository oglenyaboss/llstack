---
name: retro
description: "Conduct a retrospective on coding sessions, check past retro outcomes, and log decisions."
disable-model-invocation: true
---

The user has asked for a **retrospective**. You are suggesting improvements to the coding agent's **environment** to improve future runs.

## Steps

1. Read the `writing-for-agents` skill for the writing style guide.

2. Check prior retro history in `~/.local/share/llstack/retro-log.jsonl` (if the file exists) for entries matching the target repo and `llstack`:
   - Skip sessions already recorded in `sessions` unless the user asks to revisit them.
   - Check whether past `applied` items held in the new session or regressed.
   - Respect past `rejected` items and their `reason` rather than re-proposing them unless new evidence changes the call.

3. Read the primary sources for the session the user specifies (defaulting to the current session). Inspect lead reasoning, decisions, user corrections, and brief-vs-worker fault attribution yourself from targeted slices of the session logs; delegate only mechanical repo/config audits (scripts, CI, hooks, docs inventory) to a scout.

4. Look for candidates for improvement in these categories:

- **Navigation**: how easy was it for the agent to find the right files? Are there hidden dependencies between files? Would a **navigation pointer** make it easier? _Use when_ the session took a long time to find a piece of information.
- **Automated checks**: are there automated checks that could catch errors the agent made? Linting, typing, tests, filesystem linters? Read the repo's own check command first (`package.json`/build-tool `lint`/`check` scripts, CI workflow), so an unwired or silently broken check is the finding, not a reinvention. A repo with no **guardrail** (no pre-commit/pre-push hook and no CI job running its check command) is itself a finding. _Use when_ the agent made a mistake an automated check could have caught, or the repo has no guardrail at all.
- **Coding standards**: should the **reviewer agent** be given a new rule, or an existing rule removed or clarified? Classify the violation first: a **mechanical** one (fixed syntactic pattern, banned API, import shape, file-location rule) gets a deterministic check (linter rule, hook, or CI job) rather than prose. Reserve `CODING_STANDARDS.md` for genuine **judgement calls** no guardrail can replace. _Use when_ the reviewer agent failed to catch a mistake.
- **Global AGENTS.md**: should steering instructions move to coding standards or automated checks instead? _Use when_ `AGENTS.md` is large in the repo or global scope.
- **Tool economy**: did the agent make expensive tool calls, truncated bulk reads, or repeated retries that could be streamlined? _Use when_ the agent wasted turns or tokens on tooling friction.
- **No-ops**: look for instructions in steering files that do not change behavior versus the model's default. _Use when_ steering files are large or redundant.
- **Information access**: look for missing read-only access to runtime truth (dev/prod logs, deploy status, third-party specs). _Use when_ a crucial fact was unavailable to the agent.

5. Present the candidates to the user, ordered by severity. Separate environment/harness improvements (`llstack`) from project-specific ones.

6. After the user settles what to apply, reject, or defer, append one compact JSON line to `~/.local/share/llstack/retro-log.jsonl` (creating parent directories if needed):

```json
{"date":"YYYY-MM-DDTHH:MM+ZZZZ","repo":"<repo>","models":["<model>"],"sessions":["<session-id>"],"findings":[{"what":"...","reason":"..."}],"applied":[{"what":"...","ref":"<commit|PR|path>"}],"rejected":[{"what":"...","reason":"..."}],"open":[{"what":"...","reason":"..."}]}
```

Done when the agreed changes (if any) are verified and the retro-log line is appended and valid JSON (`jq empty`).

## Reference

### Implementation vs Review

All work goes through implementation and review. The implementation agent carries the highest **context pressure** (exploration, writing code, debugging). The review agent receives a diff with low context pressure, so coding standards belong with the reviewer rather than the implementation prompt.

### Files

- `CLAUDE.md`/`AGENTS.md`: always loaded into context; keep short and use mainly for invariants and **navigation pointers**.
- `CODING_STANDARDS.md`: read during review, not implementation; add navigation pointers to docs folders if it grows past ~1,000 lines.
- Docs: reference files reached by pointers; check existing docs before creating new ones.
- Skills: reusable workflows or user-invoked commands; follow `writing-for-agents`.
