.PHONY: help test test-live format lint

help:
	@echo "Agent Assist Migrator - Developer Commands"
	@echo "  make test       - Run offline pytest suite"
	@echo "  make test-live  - Run live GCP integration tests (requires AA_MIGRATE_SRC_PROJECT & AA_MIGRATE_DST_PROJECT)"
	@echo "  make format     - Format Python files with YAPF (Google style)"
	@echo "  make lint       - Run Pylint with .pylintrc"

test:
	@uv run pytest -m "not integration"

test-live:
	@uv run pytest -m integration -v -s

format:
	@uvx yapf -i --style=google $$(git ls-files '*.py')

lint:
	@uvx pylint --rcfile=.pylintrc $$(git ls-files '*.py')
