# Developer entry points. Every cache stays inside the repository.

export UV_CACHE_DIR := $(CURDIR)/.cache/uv
export UV_PYTHON_INSTALL_DIR := $(CURDIR)/.cache/python
export UV_PROJECT_ENVIRONMENT := $(CURDIR)/.venv

UV := uv
RUN := $(UV) run --frozen
COMPOSE := docker compose
SANDBOX_COMPOSE := docker compose -f docker-compose.yml -f sandbox/compose.sandbox.yml --profile sandbox
LINT_TARGETS := src scripts tests sandbox conftest.py

.PHONY: setup lint format test test-integration up down logs clean plan index \
	sandbox-secrets sandbox-up sandbox-down sandbox-logs check-faults record eval-recovery redteam benchmark demo record-demo eval inspect mcp mcp-http mcp-list mcp-inspect results results-check

# ============= Environment =============

setup:
	$(UV) python install 3.11 --no-bin
	$(UV) sync --frozen

# ============= Quality =============

lint:
	$(RUN) ruff check $(LINT_TARGETS)
	$(RUN) ruff format --check $(LINT_TARGETS)
	$(RUN) mypy src scripts --ignore-missing-imports

format:
	$(RUN) ruff check --fix $(LINT_TARGETS)
	$(RUN) ruff format $(LINT_TARGETS)

test:
	$(RUN) pytest -q

test-integration:
	$(RUN) pytest -q -m integration

# ============= Stack =============

up: sandbox-secrets
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

logs:
	$(COMPOSE) logs -f --tail=200

# ============= Sandbox =============

sandbox-secrets:
	$(RUN) python scripts/write_sandbox_secrets.py

sandbox-up: sandbox-secrets
	$(SANDBOX_COMPOSE) up -d --build

sandbox-down:
	$(SANDBOX_COMPOSE) down

sandbox-logs:
	$(SANDBOX_COMPOSE) logs -f --tail=200

check-faults:
	$(RUN) python scripts/check_fault_alerts.py

# records every planned incident for replay; SPLIT=dev or SPLIT=heldout
record:
	$(RUN) python scripts/run_live_incidents.py $(if $(SPLIT),--split $(SPLIT)) --skip-recorded

# ============= Demo =============

# injects one fault into the running sandbox and walks through diagnosis, approval and
# recovery; FAULT=F1 to F8; APPROVE=auto skips Slack
demo:
	$(RUN) python scripts/run_demo.py $(if $(FAULT),--fault $(FAULT)) $(if $(filter auto,$(APPROVE)),--auto-approve)

record-demo:
	bash scripts/record_demo.sh

# ============= Inspector =============

# writes the example runs, RUNS="a.json b.json", or INCIDENT=<id> from data/agent/incidents.db as
# one page to .tmp/inspector.html
inspect:
	$(RUN) python scripts/inspect_run.py $(if $(INCIDENT),--incident $(INCIDENT)) $(RUNS)

# ============= MCP =============

mcp:
	$(RUN) python -m incidentpilot.mcp_server --transport stdio

mcp-http:
	$(RUN) python -m incidentpilot.mcp_server --transport streamable-http --port 8765

mcp-list:
	$(RUN) python scripts/mcp_list_tools.py

mcp-inspect:
	npx @modelcontextprotocol/inspector $(UV) run --frozen python -m incidentpilot.mcp_server

# ============= Evaluation =============

plan:
	$(RUN) python scripts/make_incident_plan.py

index:
	$(RUN) python scripts/index_runbooks.py

eval-recovery:
	$(RUN) python scripts/eval_recovery.py

# every evaluation that runs on recorded incidents
eval: redteam benchmark

redteam:
	$(RUN) python scripts/redteam.py

benchmark:
	$(RUN) python scripts/run_benchmark.py

# fills the blocks of docs/evaluation.md from existing results files; the others stay empty
results:
	$(RUN) python scripts/render_results.py

results-check:
	$(RUN) python scripts/render_results.py --check

clean:
	rm -rf .pytest_cache .ruff_cache .mypy_cache .tmp
	find . -name __pycache__ -type d -not -path './.venv/*' -prune -exec rm -rf {} +
