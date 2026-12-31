# Task runner. `just --list` for recipes.

default:
    @just --list

# once per checkout
install:
    uv sync
    cd app && bun install --frozen-lockfile

# the lint, test, typecheck and build commands of .github/workflows/test.yml
check:
    uv run ruff check src tests
    uv run pytest -q
    cd app && bun test && bun run check && bun run build
