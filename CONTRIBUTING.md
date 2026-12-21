# Contributing to speedcheck

## Set up

Install [uv](https://docs.astral.sh/uv/), then:

```
uv sync
uv run pre-commit install
```

`uv sync` creates `.venv` with the package (editable) and the dev tools.

## Everyday commands

| Task | Command |
| --- | --- |
| Run the offline tests | `uv run pytest` |
| Tests with coverage | `uv run pytest --cov` |
| Lint | `uv run ruff check .` |
| Format | `uv run ruff format .` |
| Type-check | `uv run mypy` |
| Run the CLI | `uv run speedcheck run --type cloudflare` |
| Build | `uv build` |

The default test run never touches the network. Tests that hit real services are
marked `@pytest.mark.live` and run nightly in CI (`.github/workflows/live.yml`).

## How to add a provider

See [docs/providers.md](docs/providers.md): the provider interface, how to register a
built-in or plugin provider, and the rules every provider follows.

## Releasing

1. Move the `Unreleased` entries in `CHANGELOG.md` under a new version heading.
2. Set the same version in `pyproject.toml`.
3. Tag `vX.Y.Z` and push the tag; `.github/workflows/release.yml` builds, checks,
   publishes to PyPI through Trusted Publishing, and creates the GitHub release.
