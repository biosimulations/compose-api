.PHONY: install
install: ## Install the virtual environment and install the pre-commit hooks
	@echo "🚀 Creating virtual environment using uv"
	@uv sync
	@uv run pre-commit install

.PHONY: run
run: ##
	@echo "🚀 Run local server."
	@uv run uvicorn compose_api.api.main:app --host 0.0.0.0 --port 8000 --reload

# The client's hand-written code. `check` types it a second time as Python 3.11, the client's floor: the plain run
# types everything as the interpreter running mypy, so a 3.12+ standard-library call (Path.is_junction) passes it.
CLIENT_TYPED := $(addprefix clients/python/compose_api_client/,auth ext cli profiles.py)

.PHONY: check
check: ## Run code quality tools.
	@echo "🚀 Checking lock file consistency with 'pyproject.toml'"
	@uv lock --locked
	@echo "🚀 Linting code: Running pre-commit"
	@uv run pre-commit run -a
	@echo "🚀 Static type checking: Running mypy"
	@uv run --group viva-mcp mypy  # tests/viva_mcp imports fastmcp, from the optional viva-mcp group
	@echo "🚀 Static type checking: the hand-written client against its oldest Python (requires-python >=3.11)"
	@uv run mypy --python-version 3.11 $(CLIENT_TYPED)
	@echo "🚀 Checking for obsolete dependencies: Running deptry"
	@uv run --group viva-mcp deptry .
	@$(MAKE) --no-print-directory check-clients

.PHONY: clients
clients: ## Regenerate the OpenAPI spec and the Python client from the app (LIB_DIR=... also writes the external repo)
	@echo "🚀 Generating OpenAPI Spec"
	@uv run python compose_api/api/openapi_spec.py
	@echo "🚀 Creating HTTPX Clients"
	@scripts/generate-api-client.sh
	@if [ -d webapp/node_modules ]; then echo "🚀 Regenerating the web UI's API types"; cd webapp && npm run --silent types; \
	else echo "⚠️  webapp/node_modules missing: run 'make webapp-install' to regenerate webapp/app/api/schema.d.ts"; fi

.PHONY: cli-docs
cli-docs: ## Regenerate the command reference at the end of docs/cli.md
	@scripts/cli-docs.sh docs/cli.md

.PHONY: check-clients
check-clients: ## Fail if the committed spec or client differs from a fresh generation (docs/plan-cli.md, step A)
	@echo "🚀 Checking the OpenAPI spec and the generated client are current"
	@tmp=$$(mktemp -d) && trap 'rm -rf "$$tmp"' EXIT && \
	uv run python compose_api/api/openapi_spec.py "$$tmp/spec.yaml" >/dev/null && \
	diff -u compose_api/api/spec/openapi_3_1_0_generated.yaml "$$tmp/spec.yaml" && \
	scripts/generate-api-client.sh "$$tmp/client" >/dev/null && \
	diff -r -x __pycache__ -x utils -x ext -x cli -x auth -x profiles.py clients/python/compose_api_client "$$tmp/client" && \
	cp docs/cli.md "$$tmp/cli.md" && scripts/cli-docs.sh "$$tmp/cli.md" && diff -u docs/cli.md "$$tmp/cli.md" || \
	{ echo "❌ The spec, the client or the CLI reference is stale: run 'make clients cli-docs' and commit."; exit 1; }

.PHONY: webapp-install
.PHONY: pblang
pblang: ## Install process-bigraph-lang (SED-ML translation) in its own environment, .pblang/ (settings.pblang_python)
	@uv venv -q --allow-existing .pblang && uv pip install -q --refresh-package process-bigraph-lang --python .pblang/bin/python -r compose_api/sedml/pblang-requirements.txt

webapp-install: ## Install the web UI's npm dependencies (webapp/, Node 24)
	@cd webapp && npm ci

.PHONY: webapp-dev
webapp-dev: ## Serve the web UI on http://localhost:4200/ui/ against `make run` (COMPOSE_API_URL=... for another API)
	@cd webapp && NUXT_PUBLIC_API_BASE=$${COMPOSE_API_URL:-http://localhost:8000} npm run dev

.PHONY: webapp-build
webapp-build: ## Build the static web UI into webapp/.output/public, which `make run` then serves at /ui
	@cd webapp && npm run generate

.PHONY: webapp-check
webapp-check: ## Lint, typecheck and unit-test the web UI, and fail if its API types are stale
	@cd webapp && npm run --silent types && git diff --exit-code app/api/schema.d.ts && npm run lint && npm run typecheck && npm test

.PHONY: test
test: ## Test the code with pytest
	@echo "🚀 Testing code: Running pytest"
	@uv run python -m pytest --cov --cov-config=pyproject.toml --cov-report=xml

.PHONY: build
build: clean-build ## Build wheel file
	@echo "🚀 Creating wheel file"
	@uvx --from build pyproject-build --installer uv

.PHONY: tag
tag:
	@echo "🚀 Setting Version of ComposeAPI"
	@./tag.sh


.PHONY: clean-build
clean-build: ## Clean build artifacts
	@echo "🚀 Removing build artifacts"
	@uv run python -c "import shutil; import os; shutil.rmtree('dist') if os.path.exists('dist') else None"

.PHONY: docs-test
docs-test: ## Test if documentation can be built without warnings or errors
	@uv run mkdocs build -s

.PHONY: docs
docs: ## Build and serve the documentation
	@uv run mkdocs serve

.PHONY: help
help:
	@uv run python -c "import re; \
	[[print(f'\033[36m{m[0]:<20}\033[0m {m[1]}') for m in re.findall(r'^([a-zA-Z_-]+):.*?## (.*)$$', open(makefile).read(), re.M)] for makefile in ('$(MAKEFILE_LIST)').strip().split()]"

.PHONY: db-migrate
db-migrate: ## Auto-generate migration from model changes (usage: make db-migrate msg="description")
	@test -n "$(msg)" || (echo "Usage: make db-migrate msg=\"your message\"" && exit 1)
	@echo "🚀 Generating migration: $(msg)"
	@uv run alembic revision --autogenerate -m "$(msg)"

.PHONY: db-upgrade
db-upgrade: ## Apply all pending migrations to the database
	@echo "🚀 Applying migrations"
	@uv run alembic upgrade head

.PHONY: db-stamp
db-stamp: ## Mark existing database as current without running migrations
	@echo "🚀 Stamping database as current head"
	@uv run alembic stamp head

.PHONY: deploy
deploy: ## Apply the RKE overlay by hand (normally Flux deploys main; see CLAUDE.md)
	@echo "🚀 Deploying ComposeAPI to Site"
	@kubectl kustomize kustomize/overlays/compose-api-rke | kubectl apply -f -


.DEFAULT_GOAL := help
