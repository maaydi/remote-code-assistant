# Agents in RCA v6: setup, limits and design

This page covers [server setup](#setup) and [provider interfaces](#provider-and-execution-interfaces).
The threat model is in [security.md](security.md).

## Setup

Execution is **disabled by default** because no agents are configured. The server administrator enables one or
more built-in agents (`copilot`, `claude`) under `[agents.<name>]` or `[execution].enabled_agents` and chooses
each agent's runtime; a client cannot select the runtime in a request. Each project runs one job at a time;
`[execution] max_concurrent_jobs` (default 1, above 1 only with Docker runtimes) caps how many run at once.
`rca doctor` (or `/doctor`) checks every **enabled** agent (disabled or unconfigured agents do not fail `/doctor`)
and shows what to fix if an enabled agent is not ready.

### Docker runtime (default)

Requires Docker with a local Linux-container daemon (on Windows, Docker Desktop in Linux-container mode; on
Linux, run the server as a non-root user who can reach the daemon). Remote Docker daemons are rejected.

**Copilot (`[agents.copilot]`):**

```bash
docker build -t rca-copilot:latest docker/copilot
export COPILOT_GITHUB_TOKEN='<copilot-token>'      # fine-grained token with the "Copilot Requests" permission
rca server --config server.toml
```

**Claude Code (`[agents.claude]`):**

```bash
docker build -t rca-claude:latest docker/claude
export ANTHROPIC_API_KEY='<anthropic-api-key>'    # or CLAUDE_CODE_OAUTH_TOKEN from `claude setup-token`
rca server --config server.toml
```

`server.toml` (enable Copilot, Claude, or both):

```toml
[execution]
default_agent = "copilot"             # or "claude"
enabled_agents = "copilot,claude"     # comma-separated list (or configure [agents.<name>] tables)

[agents.copilot]
runtime = "docker"

[agents.claude]
runtime = "docker"
```

```powershell
docker build -t rca-copilot:latest docker/copilot
docker build -t rca-claude:latest docker/claude
$env:COPILOT_GITHUB_TOKEN = '<copilot-token>'
$env:ANTHROPIC_API_KEY = '<anthropic-api-key>'
rca server --config server.toml
```

Give tokens to the **server** environment only, never the client or a configuration file. The bundled images
install `ARG COPILOT_VERSION` in [docker/copilot/Dockerfile](../docker/copilot/Dockerfile) and
`ARG CLAUDE_CODE_VERSION` in [docker/claude/Dockerfile](../docker/claude/Dockerfile).
To bump either CLI, rebuild with `--build-arg COPILOT_VERSION=x.y.z` or `--build-arg CLAUDE_CODE_VERSION=x.y.z`
and run `rca doctor`: the server checks the CLI's `--version` and `--help` before every job and reports required
options that are missing. An administrator may use another trusted image through `[agents.<name>].image`; it
must have the configured `executable` (`copilot` or `claude`) on `PATH`.

How a Docker job runs: the project is copied into a temporary workspace **without `.git`**, and the agent runs there
with a read-only container root, a non-root user, dropped capabilities and no privilege escalation. Git history
and index commands therefore do not work inside the job. When the process ends, Git-ignored changes are
discarded and the other changes are checked against the original project and applied transactionally; a
concurrent change to an affected file fails the whole application, so avoid other writers meanwhile.
Repositories whose Git metadata lives outside the project directory (linked worktrees) are not supported for
execution, and hard-linked project files are rejected. Partial edits of a cancelled or failed job can still be
applied and are visible with `/status`. Nothing reaches the local machine until you run `/pull`.
A forced server kill can leave a container running; remove it with `docker rm -f rca-<job-id>`.

### Host runtime (explicit opt-in, no isolation)

Runs the installed CLI **directly in the server repository** with the server account's profile and OS
credential store (`copilot login` for Copilot, `claude auth login` for Claude). The host agent itself needs no
server-supplied token when logged in interactively, though `COPILOT_GITHUB_TOKEN` / `GH_TOKEN` / `GITHUB_TOKEN`
(for Copilot) or `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` (for Claude) can also be used. The current
isolation policy requires at least one enabled Docker-runtime agent alongside a host-runtime agent. Log in
interactively as the **same OS account** that runs the server, then configure the provider in `server.toml`:

```toml
[agents.copilot]
enabled = true
runtime = "docker"

[agents.claude]
enabled = true
runtime = "host"
executable = "claude"
```

```bash
claude auth login
rca server --config server.toml
```

- The current isolation policy requires at least one enabled Docker-runtime agent alongside a host-runtime agent.
  Host execution is not isolated; use Docker for a single-agent deployment.
- Windows `.cmd`, `.bat` and `.ps1` wrappers are rejected so that prompts are never interpreted by a shell; use
  the official native executable (`copilot.exe` or `claude.exe`).
- `HOME`, `USERPROFILE`, `COPILOT_HOME`, `CLAUDE_CONFIG_DIR` and credential-store access are preserved. A Windows
  service or another OS account does not share an interactive user's login. Provider environment variables
  (`COPILOT_GITHUB_TOKEN`/`GH_TOKEN`/`GITHUB_TOKEN` for Copilot; `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN` for
  Claude) take precedence over cached browser credentials; unset them in the server shell if interactive login is
  intended.
- Login and renewal are manual server-side operations. An expired login or an enterprise policy restriction
  shows up as a failed job and as a failing *Agent* check in `/doctor`.
- Edits happen **immediately in the repository**, including ignored files: there is no staging copy, conflict
  guard, transactional apply or rollback, and partial edits remain after failure, timeout or cancellation.
  Workspace size limits and Docker resource limits do not apply.
- Cancellation kills the process group on POSIX and the process tree (`taskkill /PID /T /F`) on Windows while the
  parent is alive. Background or detached processes can escape it: host mode is not process containment.

### Limits and tuning

Keys are configured per named agent in `[agents.<name>]` (or `[[agents]]`). Agent-specific environment aliases
such as `RCA_COPILOT_ENABLED` are not supported; use the TOML table. With no `agents` entries, execution is disabled.

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `true` | Whether this configured agent can accept jobs. |
| `runtime` | `docker` | `docker` or `host`; unset uses Docker. |
| `executable` | `copilot` / `claude` | Host runtime (and Docker entrypoint): native executable name or path. |
| `image` | `rca-copilot:latest` / `rca-claude:latest` | Docker runtime: image. Other names use `ghcr.io/rca-agents/<name>:latest`. |
| `timeout` / `max_timeout` | 1800 / 3600 s | Default and ceiling for `/run --timeout`. The timer starts when the process starts; preparing the workspace and checking the CLI take extra time. |
| `allowed_tools` | Copilot: `write,shell(git:*),...`<br>Claude: `Read,Edit,Write,Glob,Grep,Bash(git *),...` | Comma-separated provider permission rules (or `"all"`). **Not a security boundary.** |
| `max_output_bytes` | 2 MiB | Job output beyond this is truncated. |
| `max_workspace_bytes`, `max_file_bytes` | 1 GiB, 100 MiB | Docker workspace limits, checked when preparing and collecting the workspace (not a live quota). |
| `max_jobs` | 1000 | Job history limit. |

Jobs, idempotency keys and logs survive restarts by default (see [Persistence](operations.md#persistence)).
Supply `--idempotency-key` when retrying an uncertain `/run` submission so that it is not started twice.

### Per-job permissions and Fusion effort

Use `/run "task" --allow-all` (or `rca run` with the same flag) to bypass tool permission prompts for that job
on either provider (`--allow-all` on Copilot, `--dangerously-skip-permissions` on Claude).
It is off by default. Only trusted clients and tasks should use it, especially with the unisolated host runtime.
It does not bypass Docker or OS restrictions.

For Copilot Fusion effort, pass `--agent copilot --model fusion --fusion-tier high`:
`--fusion-tier` accepts `standard`, `high` and `max`, requires `--model fusion`, and is omitted by default.
`--fusion-tier` is Copilot-only and is rejected by `claude`.
The installed agent CLI is checked for each requested flag before the job starts, including during `--dry-run`.

## Provider and execution interfaces

GitHub Copilot CLI (`copilot`) and Claude Code CLI (`claude`) are the built-in providers. Other providers
register adapters against the same interfaces:

| Piece | Where | Responsibility |
|---|---|---|
| `CodingAgent` | `server/agents.py` | Provider-specific CLI inspection (`is_available()`), argument preparation and execution. `CopilotAgent` and `ClaudeAgent` are the built-in implementations. |
| `ExecutionRuntime` | `server/runtime.py` | Where the process runs: `DockerRuntime` (default, isolated workspace copy) or `HostRuntime` (explicit opt-in, no isolation). |
| `JobManager` | `server/jobs.py` | One per project, one job at a time in each (a second `/run` for that project is refused while one is active; a shared `JobSlots` counter applies `max_concurrent_jobs` across projects): idempotency keys, log buffer, timeout, cancel, snapshot after the job. Knows nothing about Copilot flags. |
| `CapabilityService` | `server/capabilities.py` | Answers `GET /api/v1/capabilities` with cached status for every configured provider. |

## The route is already generic

```text
POST /api/v1/agents/{agent}/execute      start a job with that agent
GET  /api/v1/capabilities                what this server can do right now
```

`/api/v1/agents/copilot/execute` is the `copilot` case of the generic route. A disabled configured name returns
`409`; an unknown name returns `404`; a configured name without a registered adapter cannot start a job. If an
`agent` body field is present it must match the URL (`400` otherwise); omitting it remains valid. The route chooses
the adapter, never substitutes Copilot.

The client sends `--agent NAME` when given, and otherwise the `default_agent` the server reports in
`/capabilities` (`copilot` for a server older than 3.0 that does not report one).

## What `/capabilities` promises

- Authenticated. Never contains a path or a secret: the free-text `reason` an agent gives is stripped of the
  project and home directories and of the job token, collapsed to one line and cut at 300 characters.
- Per agent: `enabled`, `available`, `version` (just the number, e.g. `1.0.114` or `2.1.334`), `runtime`, `missing_flags`, `reason`.
  `available` means a job could start now, so it is also false when a Docker runtime has no credential
  (`COPILOT_GITHUB_TOKEN` for Copilot; `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` for Claude).
- Asking an agent runs its CLI, which takes seconds, so the answer is cached for 30 seconds.
  `?refresh=true` bypasses the cache; `/doctor` always uses it so a fix shows up immediately.
- `started_at` is when this server process started. Job history survives restarts when persistence is enabled.

## Configuring agents

Use named TOML tables (or `[[agents]]` entries with a `name`):

```toml
[agents.copilot]
enabled = true
runtime = "docker"
image = "rca-copilot:latest"
timeout = 1800
max_timeout = 3600
allowed_tools = "write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)"
```

Each entry supports `enabled`, `runtime`, `executable`, `image`, `timeout`, `max_timeout`, `allowed_tools`,
`max_output_bytes`, `max_workspace_bytes`, `max_file_bytes` and `max_jobs`. Names are lowercase identifiers
starting with a letter. Enabled names must be unique; `timeout` cannot exceed `max_timeout`.
`allowed_tools = "all"` enables `--allow-all` on Copilot or `--dangerously-skip-permissions` on Claude; omitting it
keeps each provider's restricted default allowlist.
An unset runtime uses Docker. Copilot retains `rca-copilot:latest` and Claude uses `rca-claude:latest`;
other providers default to `ghcr.io/rca-agents/<name>:latest`. This is a naming convention, not a promise of
published images: build or supply a real provider image.

You can also enable providers with `[execution].enabled_agents = "copilot,claude"` (or
`RCA_EXECUTION_ENABLED_AGENTS`). The list must not be blank. Unlisted agents stay disabled, and an explicit
`enabled = false` takes precedence even for a listed agent. A listed agent without a table uses Docker and can
serve as the Docker counterpart for a host agent. Switch the default with `[execution].default_agent = "claude"`
(or `RCA_EXECUTION_DEFAULT_AGENT`); it must name an enabled agent. When unset, enabled `copilot` is the default,
otherwise the first enabled entry.

4.0 no longer reads the legacy `[copilot]` section or `RCA_COPILOT_*` environment variables. Move those values
to `[agents.copilot]`; the old `[producer]` / `[consumer]` sections, `GIT_SYNC_*` settings and `git-sync.toml`
are not configuration inputs either. See [Upgrading to v4](../README.md#upgrading-to-v4) for replacements.

`GET /api/v1/agents/available?project=NAME` returns the configured enabled names as a JSON array, without
starting any CLI or probing availability. Like capabilities, it requires authentication, `read` scope and
access to the selected project. Configuration is read at startup; restart after changing it.
`GET /api/v1/capabilities` reports all configured providers, including disabled ones, with per-provider
30-second probe caching and `?refresh=true`. The default is `[execution].default_agent` if set, otherwise enabled
Copilot, otherwise the first enabled entry.
Jobs use their selected provider's timeouts, output limits, credential, cancellation and cleanup.
There is still one active job per project, across all its agents, and a shared server-wide job limit.

## R6 agent interface

The provider adapter contract is the `is_available()` / `execute()` / `cancel()` / `finish()` shape.
Provider-specific CLI inspection and argument preparation live in each adapter:

| Modern method | Purpose |
|---|---|
| `is_available()` | Lightweight, cached CLI capability inspection without running a prompt |
| `prepare_arguments()` | Build provider-specific execution arguments |
| `execute()` | Start the provider job through its runtime |
| `cancel()` | Cancel a running provider job |
| `finish()` | Collect provider cleanup information |

The previous `check()` / `prepare()` / `start()` names remain as compatibility wrappers for 3.4.x adapters and
emit `DeprecationWarning`. New provider implementations should use `is_available()`, `prepare_arguments()`, and
`execute()`. `CopilotAgent` and `ClaudeAgent` are the built-in adapters, and `AgentRegistry` provides provider
registration for additional implementations.

To add a provider, implement a `CodingAgent` subclass and register its factory with
`register_agent_factory("provider", factory)` before starting the server. A factory receives the execution
runtime and resolved execution settings. Implement `_probe_agent_cli()` returning `AgentStatus`,
`prepare_arguments()`, `execute()`, `cancel()` and `finish()`; override `requires_token` as appropriate.
Probes may inspect `--version` and `--help` but must never execute a prompt.
Provider adapters own their CLI flags and authentication requirements. The supplied host/Docker runtimes
launch the configured `executable` and pass `COPILOT_GITHUB_TOKEN` for Copilot, `ANTHROPIC_API_KEY` or
`CLAUDE_CODE_OAUTH_TOKEN` for Claude, or `<PROVIDER>_TOKEN` for other names; adapters needing another
authentication mechanism must supply that integration themselves.
An enabled provider with no factory fails server startup explicitly.

Copilot (`copilot`) and Claude (`claude`) are bundled as built-in providers; additional adapters (e.g. Gemini,
Codex) can be registered via `register_agent_factory()`. Use Docker isolation or separate VMs/accounts for
provider deployments; host mode has the full permissions of the server account.
