.DEFAULT_GOAL := help
.PHONY: help install verify fix reset stats format lint types test cov update-template clean

help: ## Show available targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  %-16s %s\n", $$1, $$2}'

install: ## Sync the environment (runtime + dev deps)
	uv sync

verify: ## Full gate with 2-strike circuit breaker
	uv run python scripts/verify.py

fix: ## Autofix lint, format, then run the gate
	uv run python scripts/verify.py --fix

reset: ## Clear a tripped circuit breaker (after you've weighed in)
	uv run python scripts/verify.py --reset

stats: ## Gate history: runs, strikes and trips per commit
	uv run python scripts/verify.py --stats

format: ## Format code
	uv run ruff format .

lint: ## Lint
	uv run ruff check .

types: ## Strict type check
	uv run mypy

test: ## Run tests
	uv run pytest

cov: ## Run tests with coverage
	uv run pytest --cov --cov-report=term-missing

update-template: ## Pull the latest forge template changes (needs a clean git tree)
	uvx copier update --trust --skip-answered

clean: ## Remove tool caches (keeps breaker state)
	rm -rf .mypy_cache .ruff_cache .pytest_cache .coverage htmlcov
