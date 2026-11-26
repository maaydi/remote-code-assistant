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
- `ruff` (clean) and `mypy` (clean; seven modules with known typing debt are listed in `pyproject.toml`) configuration; `pytest-cov`, `ruff`, `mypy` and `build` in the `dev` extra.
- Regression test that the job manager is shut down when the server stops.

### Changed
- **One package.** The internal `git_sync` package is folded into `remote_code_assistant`; there is no
  compatibility `git_sync` import shim (it was never a public API). Internal renames: `ProducerService` →
  `SnapshotService`, `ConsumerService` → `PullService`, `ProducerClient`/`ServerClient` → one `HttpClient`,
  `ProducerError`/`ProducerUnavailableError` → `ServerError`/`ServerUnavailableError`, `GitSyncError` →
  `RcaError`, `client.producer_url` → `client.server_url`. User-visible messages say *server* and *client*.
- The entry points now live at `remote_code_assistant.cli.main:run` (`rca`, `remote-code-assistant`); reinstall to
  refresh the generated scripts.
- New transactional backups of `/fetch` go to `.git/rca/backups` instead of `.git/git-sync/backups`.
- Legacy configuration (`[producer]`/`[consumer]` sections, `client.producer_url`, `GIT_SYNC_*` variables,
  `git-sync.toml` and `~/.config/git-sync/config.toml`) still works but now prints one deprecation warning per
  item that names its replacement. Support ends in 4.0.
- The package version is defined once, in `pyproject.toml`, and read at runtime from the installed package
  metadata. The hard-coded version strings and the README version badge were removed.
- The Copilot Docker image is built with a version argument and runs as the unprivileged `node` user by default.

### Removed
- The remains of the standalone `git-sync` product: `python -m git_sync`, the `git_sync.cli.*` commands and their
  nine end-to-end tests (the product itself was already removed in 2.0).
- `install-copilot.md`, a copy of GitHub's documentation. The README now links to the official installation and
  authentication pages.
