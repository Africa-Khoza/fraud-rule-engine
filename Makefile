.DEFAULT_GOAL := help
PYTHON ?= python3
VENV := .venv
BIN := $(VENV)/bin

.PHONY: help install run migrate test lint format typecheck check up down logs test-docker load chaos

help: ## Show available targets
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  %-12s %s\n", $$1, $$2}'

install: ## Create a virtualenv and install runtime + dev dependencies
	$(PYTHON) -m venv $(VENV)
	$(BIN)/pip install -r requirements-dev.txt

run: ## Run the API locally with auto-reload (needs Postgres, see `make up`)
	$(BIN)/uvicorn app.main:app --reload

migrate: ## Apply database migrations
	$(BIN)/alembic upgrade head

test: ## Run the test suite (SQLite in-memory by default; set TEST_DATABASE_URL for Postgres)
	$(BIN)/pytest

lint: ## Lint and check formatting
	$(BIN)/ruff check .
	$(BIN)/ruff format --check .

format: ## Auto-format and fix lint issues
	$(BIN)/ruff format .
	$(BIN)/ruff check --fix .

typecheck: ## Static type checking
	$(BIN)/mypy app

check: lint typecheck test ## Everything CI would run

up: ## Build and start the full stack (API, gateway, Postgres, observability) in Docker
	docker compose up --build -d

down: ## Stop the Docker stack
	docker compose down

logs: ## Tail API logs
	docker compose logs -f api

load: ## Run the Locust load test against the gateway (LOAD_USERS, LOAD_DURATION, ...)
	docker compose --profile load run --rm --no-deps loadtest

chaos: ## Inject the full failure scenario into the running stack (run during `make load`)
	scripts/chaos.sh scenario

test-docker: ## Run the test suite in Docker against PostgreSQL
	docker compose --profile test run --rm --build tests
