setup:
    uv sync
    lefthook install

fmt:
    uv run ruff format .

fmt-check:
    uv run ruff format --check .

lint:
    uv run ruff check .

typecheck:
    uv run mypy

test:
    uv run pytest -n auto

test-legacy:
    bash skills/herdr-delegate/tests/run.sh
    node --test skills/pr-risk/tests/risk.test.mjs

check: fmt-check lint typecheck test
