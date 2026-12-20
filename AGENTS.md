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
