# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

Work towards 3.0.0 ("Clarity & release-ready"). The version number stays at 2.0.0 until the release gate passes.

### Fixed
- The server no longer crashes at startup when Copilot execution is enabled on current FastAPI/Starlette
  releases (`FastAPI.add_event_handler` no longer exists). Job shutdown now runs from a FastAPI lifespan handler.
- Token authentication no longer fails on older FastAPI releases that cannot resolve string annotations on a
  callable dependency.
- The declared dependency floors are now real: the minimum `typer` is 0.13 (0.12.x cannot parse `X | None`
  annotations). All floors are verified in CI against `ci/constraints-min.txt`.

### Added
- `LICENSE` (MIT), `SECURITY.md`, this changelog.
- Continuous integration: lint and type checks, test matrix on Windows and Linux (Python 3.11–3.13), a run
  against the minimum supported dependency versions, and a wheel build/install smoke test.
- `ruff` (clean) and `mypy` (clean; eight modules with known typing debt are listed in `pyproject.toml`) configuration; `pytest-cov`, `ruff`, `mypy` and `build` in the `dev` extra.
- Regression test that the job manager is shut down when the server stops.

### Changed
- The package version is defined once, in `pyproject.toml`, and read at runtime from the installed package
  metadata. The hard-coded version strings and the README version badge were removed.
- The Copilot Docker image is built with a version argument and runs as the unprivileged `node` user by default.

### Removed
- `install-copilot.md`, a copy of GitHub's documentation. The README now links to the official installation and
  authentication pages.
