# Agent instructions

## Workflow

- Decision owner: @oglenyaboss
- Base branch: origin/main
- Labels: needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix, rework
- Risk table: .github/risk-tiers.yml
- Check before push: `just check`
- E2E for High changes: `just test-legacy`
- First hour after a High deploy: not set up
- Reviewers: review-a (openai-codex/gpt-6.2-astra), review-b (opencode-go/deepseek-v4.1-flash) (another family); strong: skeptic (openai-codex/gpt-6.2-astra)
- GitHub Project: none

## Python tooling and invariants

- Runtime Python in `skills/` is 3.9+ and uses only the standard library. The project has no runtime dependencies; `ruff`, `mypy`, `pytest` and `pytest-xdist` are dev-only tools managed by `uv` in `.venv/`.
- Each `skills/<name>/` directory is self-contained: its scripts, roles, references and tests resolve next to the skill, not from a fixed home directory or another skill.
- `just check` runs formatting, lint, strict type checking and Python tests before a push. `just test-legacy` runs the existing Bash and Node suites; run it for High-risk changes. Tool versions live in `mise.toml`; new hooks are installed by `just setup`.
- `harnesses/pi/extensions/*.ts` and `skills/herdr-delegate/experimental/style-diff.mjs` stay TypeScript/Node; do not port them to Python.
