# Task runner (docs/24 §3). Each line is one plain command, so `just` is optional.
# Requires just >= 1.38 (working-directory attribute). Install on Windows: winget install Casey.Just
set windows-shell := ["powershell.exe", "-NoLogo", "-Command"]

default:
    @just --list

# Install backend dependencies from the lockfile
[working-directory: 'backend']
sync:
    uv sync --frozen

# Lint, format check, types, module contracts (stops at the first failure)
[working-directory: 'backend']
check:
    uv run ruff check src tests
    uv run ruff format --check src tests
    uv run mypy
    uv run lint-imports

# Validate the knowledge base YAML (docs/07 §3)
[working-directory: 'backend']
kb-validate:
    uv run delphi kb validate ../kb

# Run the backend test suite with coverage gates
[working-directory: 'backend']
test:
    uv run pytest -n auto --dist loadfile -m "not benchmark" --cov --cov-report=
    uv run pytest -m benchmark --cov --cov-append --cov-report=
    uv run coverage report --include="src/delphi/engine/*" --fail-under=95
    uv run coverage report --fail-under=80

# NFR-02 smoke load (docs/21 §5): 20 Guardian sessions/s for 2 minutes against a running stack,
# never in CI. Needs DELPHI_LOAD_URL, DELPHI_LOAD_USERNAME and DELPHI_LOAD_PASSWORD (an ADMIN).
# It writes about 2,400 payments: use a disposable stack, or demo-reset afterwards
[working-directory: 'backend']
smoke-load:
    uv run pytest -m load -s -p no:cacheprovider tests/load

# The M9 load test (docs/21 §5, #130): 20 Guardian sessions/s and 5 investigators for 10
# minutes, with Locust, against a running stack. Same variables as smoke-load, plus
# DELPHI_LOAD_METRICS_URL (the api's /metrics) for the memory check. Writes about 12,000
# payments: use a disposable stack, or demo-reset afterwards.
[working-directory: 'backend']
load:
    uv run locust -f tests/load/locustfile.py --headless -u 25 -r 25 -t 10m --host "$DELPHI_LOAD_URL" --only-summary

# The LLM path against the real model (docs/15 §8): costs money, never in CI. Needs
# DELPHI_LLM_PROVIDER=anthropic and ANTHROPIC_API_KEY; writes docs/reports/llm-eval-<date>.md
[working-directory: 'backend']
llm-eval:
    uv run delphi llm-eval

# Install frontend dependencies from the lockfile
[working-directory: 'frontend']
fe-sync:
    pnpm install --frozen-lockfile

# Frontend lint, types, format, API types drift (stops at the first failure)
[working-directory: 'frontend']
fe-check:
    pnpm lint
    pnpm typecheck
    pnpm format:check
    pnpm check:api

# Frontend tests with coverage, then the production build
[working-directory: 'frontend']
fe-test:
    pnpm test
    pnpm build

# Vite dev server against `uv run delphi api` (CONTRIBUTING: "Sign in locally")
[working-directory: 'frontend']
fe-dev:
    pnpm dev

# The whole stack from the production image: api :8000, Vite :5173 (docs/23 §10)
dev:
    docker compose up --build

# Load the `test` dataset with the personas into the running stack
seed-test:
    docker compose exec api delphi seed --if-empty --profile test --personas

# Enable the repository's git hooks (commit authorship rule)
hooks:
    git config core.hooksPath .githooks

# Start the local PostgreSQL 16 (compose.yaml)
db:
    docker compose up -d postgres

# Apply migrations to $DELPHI_DATABASE_URL
[working-directory: 'backend']
migrate:
    uv run delphi migrate

# Serve the API on :8000 (needs DELPHI_DATABASE_URL)
[working-directory: 'backend']
api:
    uv run delphi api

# Run the worker (needs DELPHI_DATABASE_URL)
[working-directory: 'backend']
worker:
    uv run delphi worker
