# Agent instructions

## Workflow

- Decision owner: @oglenyaboss
- Base branch: origin/main
- Labels: needs-triage, needs-info, ready-for-planning, ready-for-delivery, ready-for-agent, ready-for-human, wontfix, rework
- Risk table: .github/risk-tiers.yml
- Check before push: `just check`
- E2E for High changes: `just check`
- First hour after a High deploy: not set up
- Auto-deploy to live prod: no
- Reviewers: review-a (openai-codex/gpt-6.3-astra); strong: review-a (openai-codex/gpt-6.3-astra)
- GitHub Project: none

## Python tooling and invariants

- Runtime Python in `skills/` is 3.9+ and uses only the standard library. The project has no runtime dependencies; `ruff`, `mypy`, `pytest` and `pytest-xdist` are dev-only tools managed by `uv` in `.venv/`.
- Each `skills/<name>/` directory is self-contained: its scripts, roles, references and tests resolve next to the skill, not from a fixed home directory or another skill.
- `just check` runs formatting, lint, strict type checking and Python tests before a push. Tool versions live in `mise.toml`; new hooks are installed by `just setup`. Run multi-file `pytest` invocations with `-n auto` (a single test file may run directly without xdist).
- `harnesses/pi/extensions/*.ts` and `skills/herdr-delegate/experimental/style-diff.mjs` stay TypeScript/Node; do not port them to Python.

## Pi extensions and prompt-cache invariants

Pi extensions (`harnesses/pi/**`) must keep the LLM prompt prefix byte-identical (append-only) across turns within an active phase:

- Never inject changing values (timestamps such as `Date.now()`, turn counters, live token usage, clock/elapsed times, rolling metrics) into system prompt sections, `before_agent_start`, or earlier messages in `context`; per-turn mutations in `context`/`before_agent_start` invalidate OpenAI/Anthropic prompt caches from the first changed message onward.
- Never splice messages before existing history or strip/rewrite earlier messages in `context` mid-phase.
- In Pi 1.11.0+, returning `{ messages }` from `context` folds mid-conversation `system` patches (`pi.setActiveTools()` / `tool_search`) into index 0 and busts the cache; extensions that transform messages while preserving cached prefixes must use `context_with_system` (keeping `system` messages untouched in place) instead of `context`.
- Put per-turn signals append-only at the tail (`tool_result` or new tail entries) instead of rewriting earlier prompt content.
- Restrict synthetic compaction restoration to once, right after the `compactionSummary`, with deterministic content and timestamp derived from that summary (fallback `0`), and preserve it on subsequent turns.
- Any extension hooking `context`, `context_with_system`, or `before_agent_start` must have multi-turn prefix-stability tests: `next.slice(0, prev.length)` deep-equals `prev` as turns and usage grow, replaying fresh raw histories on every turn rather than feeding back prior projections (keep feeding a projection back only as a separate idempotency check).
