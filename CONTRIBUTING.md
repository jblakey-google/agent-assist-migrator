# Contributing to `agent-assist-migrator`

Thank you for helping improve `agent-assist-migrator`!

## Development Setup

```bash
uv sync
make test
make format
make lint
```

## Coding Standards
- **Python 3.11+**, zero third-party runtime dependencies (`dependencies = []` in `pyproject.toml`).
- **Google Python Style**: formatted with `yapf --style=google` and checked with `pylint --rcfile=.pylintrc`.
- **Tests**: all offline unit & CLI tests (`make test`) use `FakeCloudStore` in `tests/conftest.py` and strictly synthetic payloads—never commit real project IDs, customer configurations, API keys, or secrets. To wire up live GCP integration tests (`make test-live`) on a fork's GitHub Actions via Workload Identity Federation, run `./scripts/setup-github-wif.sh --src-project <src> --dst-project <dst>`.
- **Documentation**: keep [docs/workflow-schema.md](docs/workflow-schema.md) and [AGENTS.md](AGENTS.md) synchronized with any CLI or schema changes.
