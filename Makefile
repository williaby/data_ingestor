.PHONY: help install setup test test-fast test-pre-commit test-pr test-performance test-smoke test-with-timing lint format security clean

# Default target
.DEFAULT_GOAL := help

# Python interpreter
PYTHON := python3.11
UV := uv

help: ## Show this help message
	@echo "Usage: make [target]"
	@echo ""
	@echo "Targets:"
	@awk 'BEGIN {FS = ":.*?## "} /^[a-zA-Z_-]+:.*?## / {printf "  %-15s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

install: ## Install dependencies with uv
	$(UV) sync

setup: install ## Complete development setup
	$(UV) run pre-commit install
	@echo "Development environment ready!"

test: ## Run tests with coverage (parallelized)
	$(UV) run pytest -v -n auto --cov=src --cov-report=html --cov-report=term-missing

test-serial: ## Run tests without parallelization (for debugging)
	$(UV) run pytest -v --cov=src --cov-report=html --cov-report=term-missing

test-fast: ## Run all tests except integration, performance and slow ones (parallelized)
	$(UV) run pytest tests/ --ignore=tests/integration --ignore=tests/performance -m "not slow" -n auto --maxfail=3 --tb=short

test-integration: ## Run integration tests (parallelized, excludes slow)
	$(UV) run pytest tests/integration/ -m "not slow and not performance" -n auto -v

test-integration-all: ## Run ALL integration tests (includes slow tests)
	$(UV) run pytest tests/integration/ -m "" -n auto -v

test-pre-commit: ## Run all tests except slow, performance and contract ones, stop after 5 failures
	$(UV) run pytest tests/ -m "not slow and not performance and not stress and not contract" -n auto --maxfail=5

test-pr: ## Run PR validation tests: all except slow and performance, stop after 10 failures
	$(UV) run pytest -m "not slow and not performance and not stress" -n auto --maxfail=10

test-performance: ## Run performance tests only
	$(UV) run pytest tests/performance/ -m "performance or stress" --tb=line

test-smoke: ## Run a small set of tests: CLI, router, chunk job and chunk set
	$(UV) run pytest tests/test_cli.py tests/test_router.py tests/unit/test_chunk_job.py tests/unit/test_chunk_set.py -n auto -x

test-with-timing: ## Run tests with detailed timing analysis (serial for accurate timing)
	$(UV) run pytest --durations=20 --tb=short

test-debug: ## Run tests in debug mode (serial, verbose, stop on first failure)
	$(UV) run pytest -xvs --tb=short --pdb

lint: ## Run linting checks
	$(UV) run black --check .
	$(UV) run ruff check .
	$(UV) run mypy src
	markdownlint **/*.md
	yamllint .

format: ## Format code
	$(UV) run black .
	$(UV) run ruff check --fix .

security: ## Run security checks
	$(UV) run pip-audit --skip-editable
	$(UV) run bandit -r src

dev: ## Build the CLI image and print its usage (see docker-compose.yml)
	docker compose build
	docker compose run --rm data-ingestor --help

pre-commit: ## Run all pre-commit hooks manually
	$(UV) run pre-commit run --all-files

lint-docs: ## Lint documentation files with Claude Code commands
	@echo "Use Claude Code slash commands for document linting:"
	@echo "  /project:lint-doc docs/planning/exec.md"
	@echo "  /project:fix-links docs/planning/exec.md"
	@echo "  /project:validate-frontmatter docs/planning/exec.md"

clean: ## Clean build artifacts
	find . -type d -name "__pycache__" -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	find . -type f -name "*.pyo" -delete
	find . -type f -name "*.coverage" -delete
	rm -rf .coverage htmlcov coverage.xml
	rm -rf .pytest_cache .mypy_cache .ruff_cache
	rm -rf dist build *.egg-info
