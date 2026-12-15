# MoKama backend — developer entry points.
#
# Two supported environments:
#   * developer machine / CI : Docker (`make up`, `make down`, ...)
#   * Arena sandbox          : native services (`make sandbox-up`, ...), no Docker
#
# `make test` and friends read DATABASE_URL and REDIS_URL from the environment
# and never require Docker or testcontainers (docs/SANDBOX.md rule 1).

SHELL := /usr/bin/env bash
.SHELLFLAGS := -eu -o pipefail -c
.DEFAULT_GOAL := help

PROJECT := mokama-backend
PYTHON ?= python3
VENV ?= .venv
VENV_BIN := $(VENV)/bin
COMPOSE ?= docker compose
SANDBOX := bash scripts/sandbox_services.sh

ifeq ($(wildcard $(VENV_BIN)/python),)
RUN := $(PYTHON)
PYTEST := $(PYTHON) -m pytest
RUFF := $(PYTHON) -m ruff
MYPY := $(PYTHON) -m mypy
PIP := $(PYTHON) -m pip
else
RUN := $(VENV_BIN)/python
PYTEST := $(VENV_BIN)/python -m pytest
RUFF := $(VENV_BIN)/python -m ruff
MYPY := $(VENV_BIN)/python -m mypy
PIP := $(VENV_BIN)/python -m pip
endif

.PHONY: help
help: ## Show this help
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z0-9_.-]+:.*?## / {printf "\033[36m%-22s\033[0m %s\n", $$1, $$2}' $(MAKEFILE_LIST)

# ----------------------------------------------------------------- venv ------
.PHONY: venv
venv: ## Create the virtualenv and install runtime + dev dependencies
	$(PYTHON) -m venv $(VENV)
	$(VENV_BIN)/python -m pip install --upgrade pip
	$(VENV_BIN)/python -m pip install -e ".[dev]"

.PHONY: lock
lock: ## Regenerate requirements*.lock from pyproject.toml (needs pip>=22)
	$(PIP) install --upgrade pip
	$(RUN) scripts/build_lock.py

# -------------------------------------------------------------- sandbox ------
.PHONY: sandbox-up
sandbox-up: ## Start native PostgreSQL 16 + Redis 6.2 and verify them (no Docker)
	$(SANDBOX) start
	$(SANDBOX) status
	$(SANDBOX) verify
	@echo
	@echo "Environment prepared. Load it into your shell with:"
	@echo '  eval "$$(bash scripts/sandbox_services.sh env)"'

.PHONY: sandbox-down
sandbox-down: ## Stop the native sandbox services
	$(SANDBOX) stop

.PHONY: sandbox-env
sandbox-env: ## Print the exports for DATABASE_URL / REDIS_URL
	@$(SANDBOX) env

.PHONY: sandbox-status
sandbox-status: ## Show sandbox service status
	@$(SANDBOX) status

.PHONY: sandbox-verify
sandbox-verify: ## Verify PostgreSQL 16, the four extensions, and Redis 6.2 round trip
	@$(SANDBOX) verify

# The migration suite destroys a schema (`downgrade base`), so it must not share a
# database with anything else. CI creates `mokama_migrations_test`; locally we
# derive the name from DATABASE_URL and create it if it does not exist yet.
MIGRATION_DB_NAME ?= mokama_migrations_test

.PHONY: migration-db
migration-db: ## Create the dedicated migration test database (idempotent)
	@set -eu -o pipefail; \
	eval "$$(bash scripts/sandbox_services.sh env)"; \
	export MIGRATION_TEST_DATABASE_URL="$$($(RUN) scripts/derive_migration_db_url.py)"; \
	$(RUN) scripts/ensure_migration_database.py

.PHONY: test-sandbox
test-sandbox: sandbox-up ## Start + verify services, then run the full suite against them
	@set -eu -o pipefail; \
	eval "$$(bash scripts/sandbox_services.sh env)"; \
	$(RUN) scripts/check_test_environment.py --require-services; \
	$(PYTEST) $(PYTEST_ARGS)

.PHONY: ci-tests
ci-tests: ## The three test gates CI runs (integration must execute, then unit, then full+coverage)
	@set -eu -o pipefail; \
	eval "$$(bash scripts/sandbox_services.sh env)"; \
	export MIGRATION_TEST_DATABASE_URL="$$($(RUN) scripts/derive_migration_db_url.py)"; \
	$(RUN) scripts/ensure_migration_database.py; \
	$(RUN) scripts/check_test_environment.py --require-services; \
	echo "--- gate 1: integration suite must execute ---"; \
	$(RUN) scripts/run_pytest_with_diagnostics.py --phase integration \
	  --output-dir /tmp/mokama-ci-diagnostics -- $(PYTEST) -m integration -vv \
	  --durations=25 -o faulthandler_timeout=300 \
	  --junitxml=/tmp/mokama-ci-diagnostics/integration.xml; \
	echo "--- gate 2: unit tests ---"; \
	$(RUN) scripts/run_pytest_with_diagnostics.py --phase unit \
	  --output-dir /tmp/mokama-ci-diagnostics -- $(PYTEST) -m unit -vv \
	  --durations=25 -o faulthandler_timeout=300 \
	  --junitxml=/tmp/mokama-ci-diagnostics/unit.xml; \
	echo "--- gate 3: full suite with coverage floor ---"; \
	$(RUN) scripts/run_pytest_with_diagnostics.py --phase full \
	  --output-dir /tmp/mokama-ci-diagnostics -- $(PYTEST) -vv --durations=25 \
	  -o faulthandler_timeout=300 --cov=app --cov-report=term-missing \
	  --cov-report=xml --cov-fail-under=85 \
	  --junitxml=/tmp/mokama-ci-diagnostics/full.xml

# --------------------------------------------------------------- docker ------
.PHONY: up
up: ## Start the Docker stack (developer machine / CI only)
	$(COMPOSE) up -d --build
	@echo "API:  http://127.0.0.1:$${API_PORT:-8000}/docs"
	@echo "Live: http://127.0.0.1:$${API_PORT:-8000}/healthz"

.PHONY: down
down: ## Stop the Docker stack
	$(COMPOSE) down

.PHONY: logs
logs: ## Tail Docker logs
	$(COMPOSE) logs -f --tail=200

.PHONY: docker-validate
docker-validate: ## Validate Dockerfile and compose syntax without building
	$(RUN) scripts/validate_docker_config.py

# ------------------------------------------------------------------ api ------
.PHONY: run
run: ## Run the API locally against DATABASE_URL / REDIS_URL
	$(RUN) -m uvicorn app.main:create_app --factory --reload --host 0.0.0.0 --port 8000

.PHONY: health
health: ## Curl liveness and readiness from a running API
	@curl -fsS http://127.0.0.1:8000/healthz && echo
	@curl -sS -o /dev/null -w 'readyz=%{http_code}\n' http://127.0.0.1:8000/readyz

# ----------------------------------------------------------- migrations ------
.PHONY: migrate
migrate: ## Apply Alembic migrations (MIGRATION_DATABASE_URL, falling back to DATABASE_URL)
	$(RUN) -m alembic upgrade head

.PHONY: makemigrations
makemigrations: ## Autogenerate a migration from model changes (usage: make makemigrations M="msg")
	@test -n "$(M)" || { echo 'usage: make makemigrations M="add jobs table"'; exit 2; }
	$(RUN) -m alembic revision --autogenerate -m "$(M)"

.PHONY: downgrade
downgrade: ## Roll back one migration (usage: make downgrade [STEPS=-1])
	$(RUN) -m alembic downgrade $(or $(STEPS),-1)

.PHONY: seed
seed: ## Seed trades, employer categories and default settings (idempotent; operator values kept)
	$(RUN) scripts/seed_reference.py

.PHONY: import-locations
import-locations: ## Import LGD states/districts/blocks from DATASET_DIR (default data/locations; DRY_RUN=1 to plan only)
	$(RUN) scripts/import_locations.py --dataset-dir $(or $(DATASET_DIR),data/locations) $(if $(filter 1 true yes,$(DRY_RUN)),--dry-run,)

# ----------------------------------------------------------------- test ------
.PHONY: test
test: ## Run the whole suite (needs DATABASE_URL / REDIS_URL in the environment)
	$(PYTEST) $(PYTEST_ARGS)

.PHONY: test-unit
test-unit: ## Run unit tests only (no services required)
	$(PYTEST) -m unit $(PYTEST_ARGS)

.PHONY: test-int
test-int: ## Run integration tests; FAILS (does not skip) without real PostgreSQL and Redis
	$(PYTEST) -m integration $(PYTEST_ARGS)

.PHONY: coverage
coverage: ## Run the suite with coverage reporting and the CI floor
	$(PYTEST) --cov=app --cov-report=term-missing --cov-report=xml --cov-fail-under=85 $(PYTEST_ARGS)

# ---------------------------------------------------------------- quality -----
.PHONY: lint
lint: ## Ruff lint
	$(RUFF) check app tests scripts

.PHONY: format
format: ## Ruff autofix + format
	$(RUFF) check --fix app tests scripts
	$(RUFF) format app tests scripts

.PHONY: format-check
format-check: ## Verify formatting without changing files
	$(RUFF) format --check app tests scripts

.PHONY: typecheck
typecheck: ## mypy (strict; scope from [tool.mypy] files = app, scripts, tests)
	$(MYPY)

.PHONY: audit
audit: ## Dependency vulnerability audit (pip-audit) on the installed environment
	$(PYTHON) -m pip_audit --skip-editable --progress-spinner off

.PHONY: check
check: lint format-check typecheck ## Lint + format check + typing
	@echo "cheap checks passed"

.PHONY: docs-check
docs-check: ## Validate docs consistency and canonical references
	$(RUN) scripts/check_docs.py

.PHONY: ci
ci: check docs-check docker-validate test ## The full local gate

.PHONY: clean
clean: ## Remove caches and build artefacts
	rm -rf .pytest_cache .mypy_cache .ruff_cache htmlcov dist build *.egg-info .coverage coverage.xml
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
