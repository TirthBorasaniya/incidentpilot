# Developer entry points. Every cache stays inside the repository.

export UV_CACHE_DIR := $(CURDIR)/.cache/uv
export UV_PYTHON_INSTALL_DIR := $(CURDIR)/.cache/python
export UV_PROJECT_ENVIRONMENT := $(CURDIR)/.venv

UV := uv
RUN := $(UV) run --frozen
COMPOSE := docker compose

.PHONY: setup lint format test test-integration up down logs clean plan baseline index

# ============= Environment =============

setup:
	$(UV) python install 3.11 --no-bin
	$(UV) sync --frozen

# ============= Quality =============

lint:
	$(RUN) ruff check src scripts tests conftest.py
	$(RUN) ruff format --check src scripts tests conftest.py
	$(RUN) mypy src scripts --ignore-missing-imports

format:
	$(RUN) ruff check --fix src scripts tests conftest.py
	$(RUN) ruff format src scripts tests conftest.py

test:
	$(RUN) pytest -q

test-integration:
	$(RUN) pytest -q -m integration

# ============= Stack =============

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=200

# ============= Evaluation =============

plan:
	$(RUN) python scripts/make_incident_plan.py

index:
	$(RUN) python scripts/index_runbooks.py

baseline:
	$(RUN) python scripts/run_baseline.py

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache .tmp
	find . -name __pycache__ -type d -not -path './.venv/*' -prune -exec rm -rf {} +
