# runnerd's development targets. runnerd itself needs no install: it is one file, standard library only.
.DEFAULT_GOAL := help

PYTHON_FILES := runnerd.py tests

.PHONY: help bootstrap test lint format clean

help: ## Show the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-10s %s\n", $$1, $$2}'

bootstrap: ## Install the development tools into the active virtualenv
	pip install --upgrade pip setuptools
	pip install -r requirements-dev.txt

test: ## Run the tests
	pytest -v

lint: ## Check formatting and lint, without changing any file
	black --check .
	pylint $(PYTHON_FILES)

format: ## Format the code with black
	black .

clean: ## Remove caches
	find . -type d -name __pycache__ -prune -exec rm -rf {} +
	find . -type f -name '*.pyc' -delete
	rm -rf .pytest_cache
