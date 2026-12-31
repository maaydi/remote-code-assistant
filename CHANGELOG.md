# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [6.0.0] - 2026-12-31

### Added
- Built-in **Claude Code** (`claude`) provider adapter (`ClaudeAgent` in `server/agents.py`) alongside `copilot`,
  registered out of the box with Docker (`docker/claude/Dockerfile`, default image `rca-claude:latest`) and
  host (`runtime = "host"`, `executable = "claude"`) support.
- Native Claude credentials (`ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`) with container `CLAUDE_CONFIG_DIR=/tmp/claude`,
  automatic literal log/error redaction, and `claude auth login` support in host mode.
- `[execution].enabled_agents` (`RCA_EXECUTION_ENABLED_AGENTS`): comma-separated list of agents to enable
  (e.g. `"copilot,claude"`), alongside `[agents.<name>]` tables.
- `[execution].default_agent` (`RCA_EXECUTION_DEFAULT_AGENT`): choose `"copilot"` (default) or `"claude"` as the
  server's default agent.
- `--agent` tab completion in the TUI shell (`RcaCompleter`) and multi-agent display in `/info`.

### Changed
- `AgentConfig` resolves provider-specific default `executable` (`"claude"` for `claude`) and `allowed_tools`
  (`Read,Edit,Write,Glob,Grep,Bash(git *),Bash(python *),Bash(pytest *),Bash(npm *)` for `claude`) when not
  explicitly configured. `--allow-all` (and `allowed_tools = "all"`) maps to `--dangerously-skip-permissions` on
  `claude`; `--fusion-tier` remains Copilot-only and is rejected for `claude`.
- `/doctor` checks **only enabled agents**: disabled or unconfigured providers never fail `/doctor`; when multiple
  agents are enabled (e.g. `copilot,claude`), all enabled agents must be ready for `/doctor` to pass.
- `DockerRuntime` uses provider-specific container directories (`COPILOT_HOME=/tmp/copilot` for Copilot,
  `CLAUDE_CONFIG_DIR=/tmp/claude` for Claude) and `HostRuntime`/`DockerRuntime` report provider-specific CLI
  diagnostics.

### Fixed
- `create_agent_instance()` no longer overwrites `runtime = "host"` agent settings with a default Docker Copilot
  configuration.

### Upgrade
- Upgrade the client and server together (`pip install -U .` or `pip install -e .` in a development checkout) so
  `rca --version` reports `6.0.0`.
- To enable Claude on the server, build `docker build -t rca-claude:latest docker/claude`, set `ANTHROPIC_API_KEY`
  (or `CLAUDE_CODE_OAUTH_TOKEN`), and configure `[agents.claude]` or `[execution].enabled_agents`.

## [5.0.0] - 2026-12-31

### Added
- `[server].projects_root` (`rca server --projects-root PATH`, `RCA_SERVER_PROJECTS_ROOT`): every Git
  repository directly inside it is a project named after its folder. Projects are discovered while the server
  runs, so a new clone is served without a restart and a removed one stops answering (a running job finishes
  first). Each project's runtime is built on first use.
- `[server].exclude`: folder-name globs that are never served. Hidden folders, invalid names, names that differ
  only in letter case, nested repositories, symlinks and Windows junctions are never served.
- `[client].projects_root` (`--projects-root`, `RCA_CLIENT_PROJECTS_ROOT`): project `NAME` is
  `<projects_root>/NAME`. Default: the parent of the clone you are in, otherwise the current directory.
- `/ls` (and `rca ls`) lists the server's projects with their clones on this machine and marks the one in use.
- `GET /api/v1/projects/{name}` returns one project (`name`, `agents`, `execution_enabled`) or 404
  `no project with name "NAME"`. `GET /api/v1/projects?refresh=true` rescans the projects root.
- `/doctor` has a *Projects root* check.

### Changed
- The project is the folder you are in: one-shot commands (`rca status`, `rca pull`, ...) work on
  `<projects_root>/NAME` when run inside it. A session starts there, or with no project (prompt `~ >`).
- `/use NAME` switches the session to any project the server has, with no client mapping. `/use -` goes back,
  and `/use` alone shows the current project. A missing local clone is a warning: remote commands (`/run`, `/jobs`,
  `/logs`) work, local ones (`/pull`, `/diff`, `/status`, `/undo`, `/commit`, `/import-commits`, `/checkpoint`)
  say where the clone is expected. There is no check that the clone shares history with the server.
- On `rca server` every project-scoped route requires `project` (400 `no project selected`); invalid names are
  400 before any file system access; unknown projects are 404 `no project with name "NAME"`.
- A project that a limited token may not use now answers 404 like a missing project, instead of 403.
- Without a project, *Project selected* in `/doctor` is a warning instead of a failure. A missing clone is a
  warning, and the clone check is skipped while no project is selected.
- State: without `state_dir`, each project keeps its per-repository folder (the one a 4.x single-project server
  used); the audit log folder is keyed by the projects root. State and token files must be outside the
  projects root.
- `rca init`: the server writes `projects_root`; the client writes its `projects_root` and no per-project
  tables.

### Removed
- `[server].project`, `[client].project`, `[client].use`, `[projects.<name>]` (`path`, `enabled`,
  `local_path`), `RCA_SERVER_PROJECT`, `RCA_CLIENT_PROJECT`, `RCA_CLIENT_USE`. A configuration that still uses
  them fails with a message naming the replacement.
- `rca --project PATH`, `rca --use NAME`, `rca server --project PATH`, `rca use`, `rca projects`, `/projects`.

### Upgrade
- Upgrade the client and the server together. Replace `project = "/srv/my-app"` with
  `projects_root = "/srv"`; this also serves the other repositories in `/srv` unless you `exclude` them.
- Run `pip install -U .` (or `pip install -e .` in a development checkout) so the installed metadata reports 5.0.0.

## [4.0.2] - 2026-12-24

### Added
- `/import-commits N` (also `rca import-commits N`) cherry-picks the last N commits from the server's `HEAD`
  onto the current local branch, oldest first. Git preserves commit messages and authors, creating local
  commits without pushing. `/pull` still transfers only uncommitted server changes.
- Import requires a clean local working tree and index, a range with no merge commits, and the original parent
  of the oldest selected commit if it has one. If Git reports a conflict, resolve and stage it, then run
  `git cherry-pick --continue`, or run `git cherry-pick --abort` to undo the in-progress import.

### Upgrade
- Upgrade both the client and the server to 4.0.2 or later to use commit import.

## [4.0.0] - 2026-12-12

### Added
- R6 multi-agent infrastructure: `[agents.<name>]` / `[[agents]]` configuration, registered provider factories,
  per-project registries, agent-selected execution and capabilities for every configured provider.
- Authenticated `GET /api/v1/agents/available` lists enabled names without probing CLIs; requires `read` scope
  and project access. Provider probes are cached independently and refreshed with `?refresh=true`.
- Modern adapter contract: `is_available()`, `prepare_arguments()`, `execute()`, `cancel()` and `finish()`.
  Copilot is the built-in reference; no Claude/Gemini adapter or provider image is bundled.

### Changed
- Legacy agent adapter method wrappers remain available for 3.x integrations with deprecation warnings.
- Job execution, credentials, output limits, timeouts and cancellation use the selected provider.
  One active job per project and the server-wide concurrency limit apply across providers.

### Removed
- Deprecated `/fetch`, `/copilot`, `/job` and `/cd` command aliases, their CLI subcommands, and remote-project
  positional selection. Use `/pull`, `/run --agent`, `/logs --follow`, `/use`, and the global `--use NAME` option.
- Legacy `[producer]` / `[consumer]` settings, `client.producer_url`, `[copilot]`, `RCA_COPILOT_*`, `GIT_SYNC_*`,
  `GIT_SYNC_CONFIG`, and `git-sync.toml` config discovery. Use `[server]`, `[client]`, `[agents.<name>]`, and
  supported `RCA_*` settings instead.
- `POST /api/v1/commit`. Remote checkpoints use `/api/v1/checkpoint`; local `/commit` remains the only commit
  command.

### Fixed
- Legacy adapters without a provider name continue to handle Copilot jobs; legacy availability checks still work.
- Host-runtime concurrency validation retains the 3.4 isolation restriction.
- Agent URL/body mismatches are rejected rather than executing the wrong provider.
- Persistent 3.4 Copilot idempotency keys remain replayable after upgrade.

## [3.4.0] - 2026-12-07

"One server, several projects". See the README (*Several projects on one server*) and `docs/operations.md`.

### Added
- Multi-project server: `[projects.<name>]` entries with a `path` expose several repositories, each with its own
  snapshots, jobs, checkpoints and state. Entries can be switched off with `enabled = false`. Paths must be
  distinct repositories (no duplicates, no nesting, no names that differ only in case).
- `[execution] max_concurrent_jobs` (default 1): jobs running at once across projects. Each project still runs one
  job at a time. Values above 1 require `copilot.runtime = "docker"`; a job over the limit answers 409.
- Every API call names its project (`project` query parameter, or the body field for execute, checkpoint and
  commit). It is required when the server exposes more than one; unknown project is 404. `GET /api/v1/projects`
  returns names only, never paths.
- Project-limited tokens: `rca token create NAME --projects a,b` (kept by `rotate`, shown by `list`). A token only
  sees and reaches its projects (403 otherwise). `RCA_TOKEN` and tokens without `--projects` reach all of them.
- Client mapping `[projects.<name>] local_path`, `rca --use NAME` / `client.use` / `RCA_CLIENT_USE`, `/use NAME`
  to switch inside a session (it requires a mapped Git clone: `no local mapping for project 'X'` otherwise) and
  a `/projects` that shows each project's local clone. `rca init` on a several-project server writes the mapping
  for the current clone.
- `/doctor` check *Project selected* (`project`), between `token` and `tls`. `agent` and `remote_tree` are skipped
  when no project could be chosen.
- Audit entries carry a `project` field (`-` when none). `/info` shows the project limits of the token, the other
  projects and `N jobs at once`.
- API (additive): `limits.max_concurrent_jobs` and `token_projects` in `/capabilities`.

### Changed
- State with several projects: each project keeps its own folder (with `state_dir`: `<state_dir>/projects/<name>`);
  the audit log is per server. A single project keeps the 3.3 layout and file locations.
- `render_toml` (`rca init`, `rca config`) writes nested tables such as `[projects.my-api]`.
- A client that finds several projects and cannot tell which one this clone is now stops with an error naming
  the fix, instead of failing later. A server with one project behaves as before, and `[server].project` remains
  the shorthand for a single project.
- Naming a remote project on a command (`rca status NAME`) is deprecated in favour of `rca --use NAME status`.

### Migration
- Nothing to do for a single project: configuration, state folders and tokens keep working.
- To expose more, replace `[server].project` with `[projects.<name>] path` entries (the two cannot be mixed) and
  add `[projects.<name>] local_path` on each client. Upgrade server and clients together: an older client does
  not send `project` and is refused by a server that exposes several.

## [3.3.1]

### Added
- Copilot Fusion support with per-job effort tiers: `standard`, `high`, and `max`.
- Per-job `--allow-all` support to grant Copilot access to all tools, paths, and URLs instead of the configured allowlist.

## [3.3.0] - 2026-12-03

"Operate it like a service". See `docs/operations.md`.

### Added
- Job and log persistence (append-only JSONL under a state directory outside the project) with retention
  (`retention_days`); jobs interrupted by a restart are marked `failed` (`INTERRUPTED`). `/jobs` and `/doctor`
  no longer say history is cleared on restart when persistence is on.
- Audit log (`audit.jsonl`): who, when, what; no request or response content.
- Scoped tokens (`read`, `run`, `checkpoint`) via a token file and `rca token create|rotate|revoke|list`;
  changes apply without a restart. `RCA_TOKEN` keeps all scopes.
- Rate limiting and failed-login lockout (429 with `Retry-After`).
- Completion notifications through a generic webhook or ntfy (`[notifications]`).
- systemd unit and Windows service installer (`docs/`); untested on a real service manager.

### Added
- `/checkpoint --no-verify` (and `rca checkpoint --no-verify`) skips the server's Git hooks, for repositories
  whose pre-commit hooks take longer than the client's request timeout. Without it, `/checkpoint` notes that
  hooks are running and may take a while. Older servers are unaffected: the field is only sent when set.

## [3.2.0] - 2026-12-03

"Review-friendly workflow".

### Added
- `/pull --job ID` to pull the retained snapshot of one finished job without including later remote edits; the
  server retains changes for its five most recent jobs. Files that were already modified before the job are
  reported as skipped because their job-only content cannot be isolated safely.
- `/pull --to-branch NAME` to create and switch to a new local review branch before applying changes. A failed
  apply rolls back both the working tree and the newly created branch.
- `/pull --as-patch FILE` to write a patch without touching the working tree. Binary and non-UTF-8 files are
  reported as omitted; a patch can be partial.
- Local `/commit -m` (and `rca commit`) to commit exactly the paths recorded by the last pull in the local clone.
  Hooks run, the server is not contacted, and nothing is pushed. `/checkpoint` remains the remote commit command.
- Client-side `[prompts]` templates, `/prompts`, and `/run @template key=value` for repeatable tasks.

### Fixed
- A failed job baseline capture no longer exposes the entire remote working tree as that job's changes; job-scoped
  pulls now refuse with an explanation.
- Local commits restore the original Git index if staging or a hook fails, so a rejected commit does not leave
  the pulled paths staged in place of the index state from before the attempt.

## [3.1.0] - 2026-11-30

"Comfortable terminal and review". Everything is additive: no command, option, exit code or `/api/v1` route changed
its meaning, and 3.0 clients and servers keep working together (a 3.1 client falls back to polling against a 3.0 server).

### Added
- **Comfortable terminal** (optional extra: `pip install "remote-code-assistant[tui]"`, which adds `prompt_toolkit`
  and `rich`). In an interactive terminal the session now has persistent history with suggestions and Ctrl+R search,
  Tab completion of commands, `--options`, job ids and the project name (deprecated and reserved names are not offered),
  multi-line prompts (Enter continues inside an open quote or after a trailing `\`; `Esc`+`Enter` or Ctrl+J adds a line),
  a status bar (project · server · running job, red when the server stops answering) and a table for `/jobs`.
  Piped input, `rca --plain` / `RCA_PLAIN=1`, a missing extra or a terminal that cannot be driven keep the plain
  `input()` prompt, with identical command behavior. History lives in `history` next to the client configuration;
  `RCA_NO_HISTORY=1` keeps none.
- **`/diff [path] [--remote] [--no-untracked]`** (and `rca diff`): a unified diff of what `/pull` would change in your
  local files, with conflicts marked, binary files reported and line-ending-only differences ignored. `--remote` shows
  what the agent changed on the server since its last commit. Writes nothing.
- **`/undo [--dry-run] [--force] [--yes]`** (and `rca undo`): restores the local working tree to its state before the
  last pull, through the transactional applier and the backups every pull keeps. Files changed since the pull block it
  (exit `4`) unless `--force`, which backs them up first. Repeating it goes one pull further back. Pulls made by 3.0
  recorded too little to be undone and are ignored. Local only: no server contact.
- **Live job output.** `/run` and `/logs --follow` use Server-Sent Events and resume a dropped connection from the last
  offset; polling remains the automatic fallback (older servers, a failing stream) and `--poll` forces it.
- API (additive): `GET /api/v1/jobs/{id}/stream` (SSE; `id:` is the log offset, `Last-Event-ID` or `?offset=` resumes;
  `log`, `end` events and keepalive comments) and `GET /api/v1/changes/{id}/diff?path=` (the snapshot against the
  server's HEAD; `path` only filters the snapshot's own names). Both require the token. `/api/v1/jobs/{id}/logs` is unchanged.
- Pull transactions now record what they wrote (`meta.json`, and `written_sha256` per path in `manifest.json`; the
  existing manifest layout is unchanged otherwise).
- Tests for all of the above, including a headless prompt (real key handling through `prompt_toolkit`'s pipe input), the
  SSE route and client against a real server, resume after a dropped stream, and undo conflicts and rollback.

### Changed
- `/pull` ends with a hint that `/undo` can take it back.
- The CI package job also installs the wheel with the `[tui]` extra; the minimum-versions job pins `prompt_toolkit` and
  `rich` floors (`3.0.40`, `13.0.0`).
- The "plain prompt" and "log streaming polls" limitations of 3.0 are resolved; the README roadmap marks 3.1 as shipped.

### Fixed
- CLI options now reject duplicates, including aliases and combined short flags, like slash commands.
- A piped session stops at its first command failure and returns the failure's exit code; interactive sessions
  continue after errors.
- `/status` groups changes by staged, unstaged, untracked, renamed and deleted, with local presence. Groups can
  overlap and the summary counts each file once. Older servers continue to display ungrouped status.
- Pulls containing only new files retain a transaction manifest; failure to write it rolls the pull back.
- Added a regression test for literal token redaction and its documented encoded-secret limitation.

## [3.0.0] - 2026-11-27

"Clarity & release-ready".

### Fixed
- The server no longer crashes at startup when Copilot execution is enabled on current FastAPI/Starlette
  releases (`FastAPI.add_event_handler` no longer exists). Job shutdown now runs from a FastAPI lifespan handler.
- Token authentication no longer fails on older FastAPI releases that cannot resolve string annotations on a
  callable dependency.
- The minimum `typer` is now 0.15.4: 0.13/0.14 crash on `--help` when paired with Click 8.2 or newer, which a plain
  `pip install` of the older floor could resolve. Verified in the minimum-versions CI job.
- The declared dependency floors are now real (0.12.x of `typer` could not parse `X | None` annotations, and old
  FastAPI could not resolve the authenticator's annotations). All floors are verified in CI against
  `ci/constraints-min.txt`.

### Added
- **Diagnostics.** `/doctor` (and `rca doctor [--json]`) runs ordered checks and prints a fix for each problem:
  server reachable, token accepted, transport security (plain HTTP to a non-loopback host and `--insecure` are
  warnings), client/server version compatibility, local Git working tree, local `git`, the server's agent
  (enabled, ready, version, runtime, missing CLI options) and the remote working tree. Checks that cannot run
  (for example the token check when the server is down) are shown as skipped. Exit code `0` unless a check failed
  (warnings are fine), `1` otherwise; with `--json` stdout carries only the report.
  Backups left by a 2.x pull in `.git/git-sync/backups` are mentioned when present.
- `/info` (and `rca info`): connection and TLS state, client/server/API versions, when the server started, project,
  local path, whether the agent is ready, and the server's limits. The shell banner now has an `Agent` line and a
  `/doctor` hint.
- `GET /api/v1/capabilities` (authenticated, additive): server and API version, project name, default agent, per-agent
  `{name, enabled, available, version, runtime, missing_flags, reason}`, limits, whether TLS is in use, and the server's
  start time. No paths and no secrets. The agent probe is cached for 30 seconds; `?refresh=true` bypasses the cache.
- `POST /api/v1/agents/{agent}/execute`: one route for every agent (`/agents/copilot/execute` is its `copilot` case);
  an unknown agent is `404`. `/run` without `--agent` uses the `default_agent` the server reports.
- `POST /api/v1/checkpoint`, the new name of `POST /api/v1/commit`. The client uses it; the old path keeps answering
  for all of 3.x and now sends a `Deprecation: true` header (and a `Link` to its successor). Removed in 4.0.
- `docs/agents.md`: how agents, runtimes and the job manager fit together, and why the agent interface is redesigned
  in 3.5 rather than now. It now also holds the agent setup (Docker image, host mode, limits) that used to be in the README.
- `docs/security.md`: the threat model, the controls the product provides, what it does not protect against, and a
  hardening checklist.
- README restructured: what it is, 5-minute quick start for Windows and Linux, daily workflow, command reference with a
  side column, configuration, agent setup, security model, troubleshooting (every `/doctor` hint), migration from 2.x,
  roadmap and known limitations, development.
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
- New transactional backups of a pull (then `/fetch`, now `/pull`) go to `.git/rca/backups` instead of `.git/git-sync/backups`.
- Legacy configuration (`[producer]`/`[consumer]` sections, `client.producer_url`, `GIT_SYNC_*` variables,
  `git-sync.toml` and `~/.config/git-sync/config.toml`) still works but now prints one deprecation warning per
  item that names its replacement. Support ends in 4.0.
- The package version is defined once, in `pyproject.toml`, and read at runtime from the installed package
  metadata. The hard-coded version strings and the README version badge were removed.
- The Copilot Docker image is built with a version argument and runs as the unprivileged `node` user by default.
- **New command language** (the same names in the shell and as `rca <command>`): `/pull` (was `/fetch`),
  `/checkpoint` (was `/commit`), `/run` (was `/copilot`; the agent is an argument: `--agent copilot`),
  `/logs <id> [--follow]` (was `/job`), `/jobs [id]` (now also shows one job), `/use` (was `/cd`),
  `/status` (now also says whether each remote change is already in your local tree), `/cancel` and `/projects`
  keep their names. `/help` groups commands as Session / Inspect / Run / Sync / Remote Git; `/help --all` also lists
  deprecated and reserved names.
- Every line that reports a change starts with the side it happened on, `[remote]` or `[local]`, and confirmation
  prompts name the side (`Apply 5 change(s) to your LOCAL working tree?`, `Commit 3 file(s) in the REMOTE server
  repository?`). Colors honor `NO_COLOR` and are never written to a pipe.
- Process exit codes are now identical for `rca <command>` and its slash command: `0` ok, `1` command failed,
  `2` usage/configuration error, `3` server unreachable or token rejected, `4` pull blocked by conflicts,
  `5` job failed, `6` job timed out, `7` job cancelled, `130` interrupted. Previously conflicts exited 3 and
  server errors 4.
- Job IDs may be given as any unique prefix of at least four characters; `/jobs` prints the first twelve.
- Additive API fields on jobs: `agent`, `created_at`, `finished_at` (older clients ignore them). All routes are unchanged.
- One option parser for all slash commands: unknown, repeated and valueless options are rejected consistently, and
  `--` lets a task start with a dash inside the session (`/run -- "-x"`); on the command line use `--prompt "-x"`,
  because the shell-level parser consumes `--`.

### Known limitations
- Job history, idempotency keys and logs are kept in memory: they are cleared when the server restarts, and
  `/info`, `/jobs` and `/doctor` say so (the server's start time is shown). Persistence is planned for 3.3.
- One agent (Copilot) and one project per server. `/capabilities` already reports agents as a list so that
  adding agents later is not a breaking change (3.5); projects follow in 3.4.
- `/status` lists changes by operation and presence in your tree; grouping them as staged / unstaged / untracked needs
  an additive field the server does not send yet.

### Deprecated (removed in 4.0)
- `/fetch`, `/copilot`, `/job`, `/cd` and the CLI subcommands `rca fetch`, `rca copilot`, `rca job`. They still work,
  are hidden from `--help`, and print one line on stderr (`/fetch is deprecated; use /pull`).
- Naming a remote project on a command (`rca status NAME`, `rca copilot --project NAME`); use `rca use NAME`.
  A server exposes one project in 3.x.

### Migration from 2.x
| 2.x | 3.x |
|---|---|
| `/fetch`, `rca fetch` | `/pull`, `rca pull` (same flags) |
| `/copilot --prompt "…"`, `rca copilot` | `/run "…"`, `rca run "…"` (`--agent copilot` is the default) |
| `/job <id>`, `rca job <id>` | `/logs <id> --follow`, `rca logs <id> --follow` |
| `/cd`, `rca … --project` | `/use`, `rca use` |
| `/commit -m "…"`, `rca commit` | `/checkpoint -m "…"`, `rca checkpoint`. `/commit` no longer runs: it exits with code 2 and explains the choice between `/checkpoint` (server repository) and `git commit` (your clone). |
| Scripts that test exit codes 3 or 4 | Conflicts are now 4; an unreachable server or rejected token is 3. |

### Removed
- The remains of the standalone `git-sync` product: `python -m git_sync`, the `git_sync.cli.*` commands and their
  nine end-to-end tests (the product itself was already removed in 2.0).
- `install-copilot.md`, a copy of GitHub's documentation. The README now links to the official installation and
  authentication pages.
