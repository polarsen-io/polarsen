# Lint and typecheck the core backend
check:
    uv run ruff check
    uv run ty check
    uv run padmy migrate verify-files --sql-dir sql/migrations

# Run the full backend Docker test suite
test:
    ./bin/tests.sh

# Fast lint, typecheck, unit tests, and entrypoint check for packages/polarsen-cli
cli-check:
    uv sync --locked --package polarsen-cli
    uv run --no-sync ruff check packages/polarsen-cli/src packages/polarsen-cli/tests
    uv run --no-sync ty check --project packages/polarsen-cli
    uv run --no-sync pytest -c packages/polarsen-cli/pyproject.toml packages/polarsen-cli/tests
    uv run --no-sync polarsen version

# Build the standalone polarsen-cli wheel and sdist
cli-build:
    uv build --package polarsen-cli
