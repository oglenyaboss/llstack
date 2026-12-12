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

pi-test:
    bun test ./harnesses/pi/tests

test: pi-test
    uv run pytest -n auto

check: fmt-check lint typecheck test
