.PHONY: help test format lint

help:
	@echo "Agent Assist Migrator - Developer Commands"
	@echo "  make test    - Run pytest test suite"
	@echo "  make format  - Format Python files with YAPF (Google style)"
	@echo "  make lint    - Run Pylint with .pylintrc"

test:
	@uv run pytest

format:
	@uvx yapf -i --style=google $$(git ls-files '*.py')

lint:
	@uvx pylint --rcfile=.pylintrc $$(git ls-files '*.py')
