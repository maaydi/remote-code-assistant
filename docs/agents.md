# Agents: setup, limits and design

This page has two parts: how to set an agent up on the server ([Setup](#setup)) and how the code is organised
([What exists in 3.0](#what-exists-in-30)). The threat model is in [security.md](security.md).

## Setup

Execution is **disabled by default**. The server administrator enables it and chooses the runtime in the server
configuration or environment; a client cannot select the runtime in a request. Each project runs one job at a time; with several projects
`[execution] max_concurrent_jobs` (default 1, above 1 only with the Docker runtime) caps how many run at once.
`rca doctor` (or `/doctor`) shows whether the agent is ready and what to fix if it is not.

### Docker runtime (default)

Requires Docker with a local Linux-container daemon (on Windows, Docker Desktop in Linux-container mode; on
Linux, run the server as a non-root user who can reach the daemon). Remote Docker daemons are rejected.

```bash
docker build -t rca-copilot:latest docker/copilot
export RCA_COPILOT_ENABLED=true
export COPILOT_GITHUB_TOKEN='<copilot-token>'      # fine-grained token with the "Copilot Requests" permission
rca server
```

```powershell
docker build -t rca-copilot:latest docker/copilot
$env:RCA_COPILOT_ENABLED = 'true'
$env:COPILOT_GITHUB_TOKEN = '<copilot-token>'
rca server
```

Give the token to the **server** environment only, never the client or a configuration file. The image installs
the Copilot CLI version in `ARG COPILOT_VERSION` of [docker/copilot/Dockerfile](../docker/copilot/Dockerfile).
To bump it, rebuild with `--build-arg COPILOT_VERSION=x.y.z` and run `rca doctor`: the server checks the CLI's
`--version` and `--help` before every job and reports required options that are missing. An administrator may use
another trusted image through `copilot.image`; it must have `copilot` on `PATH`.

How a Docker job runs: the project is copied into a temporary workspace **without `.git`**, and Copilot runs there
with a read-only container root, a non-root user, dropped capabilities and no privilege escalation. Git history
and index commands therefore do not work inside the job. When the process ends, Git-ignored changes are
discarded and the other changes are checked against the original project and applied transactionally; a
concurrent change to an affected file fails the whole application, so avoid other writers meanwhile.
Repositories whose Git metadata lives outside the project directory (linked worktrees) are not supported for
execution, and hard-linked project files are rejected. Partial edits of a cancelled or failed job can still be
applied and are visible with `/status`. Nothing reaches the local machine until you run `/pull`.
A forced server kill can leave a container running; remove it with `docker rm -f rca-<job-id>`.

### Host runtime (explicit opt-in, no isolation)

Runs the installed CLI **directly in the server repository** with the server account's Copilot profile and OS
credential store. Neither Docker nor a token is needed. Log in once, interactively, as the **same OS account**
that runs the server:

```bash
copilot login
export RCA_COPILOT_ENABLED=true
rca server --copilot-runtime host
```

```powershell
copilot login
$env:RCA_COPILOT_ENABLED = 'true'
rca server --copilot-runtime host
```

Or in the server configuration:

```toml
[copilot]
enabled = true
runtime = "host"
executable = "copilot"
```

- `--copilot-executable` or `RCA_COPILOT_EXECUTABLE` selects a native executable by name or full path. Windows
  `.cmd`, `.bat` and `.ps1` wrappers are rejected so that prompts are never interpreted by a shell; use the
  official native `copilot.exe`.
- `HOME`, `USERPROFILE`, `COPILOT_HOME` and credential-store access are preserved. A Windows service or another OS
  account does not share an interactive user's login. `COPILOT_GITHUB_TOKEN`, `GH_TOKEN` or `GITHUB_TOKEN` take
  precedence over cached browser credentials; unset them in the server shell if browser login is intended.
- Login and renewal are manual server-side operations. An expired login or an enterprise policy restriction
  shows up as a failed job and as a failing *Agent* check in `/doctor`.
- Edits happen **immediately in the repository**, including ignored files: there is no staging copy, conflict
  guard, transactional apply or rollback, and partial edits remain after failure, timeout or cancellation.
  Workspace size limits and Docker resource limits do not apply.
- Cancellation kills the process group on POSIX and the process tree (`taskkill /PID /T /F`) on Windows while the
  parent is alive. Background or detached processes can escape it: host mode is not process containment.

### Limits and tuning

All keys are in the server's `[copilot]` section, each also available as `RCA_COPILOT_<KEY>`:

| Key | Default | Meaning |
|---|---|---|
| `enabled` | `false` | Master switch. |
| `runtime` | `docker` | `docker` or `host`. |
| `executable` | `copilot` | Host runtime: native executable name or path. |
| `image` | `rca-copilot:latest` | Docker runtime: image. |
| `timeout` / `max_timeout` | 1800 / 3600 s | Default and ceiling for `/run --timeout`. The timer starts when the process starts; preparing the workspace and checking the CLI take extra time. |
| `allowed_tools` | `write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)` | Comma-separated Copilot permission rules. **Not a security boundary.** |
| `max_output_bytes` | 2 MiB | Job output beyond this is truncated. |
| `max_workspace_bytes`, `max_file_bytes` | 1 GiB, 100 MiB | Docker workspace limits, checked when preparing and collecting the workspace (not a live quota). |
| `max_jobs` | 1000 | Jobs kept in memory per server run. |

Jobs, idempotency keys and logs are in memory and cleared when the server restarts. Supply `--idempotency-key`
when retrying an uncertain `/run` submission so that it is not started twice.

### Per-job permissions and Fusion effort

Use `/run "task" --model fusion --fusion-tier high --allow-all` (or `rca run` with the same arguments).
`--fusion-tier` accepts `standard`, `high` and `max`, requires `--model fusion`, and is omitted by default.
`--allow-all` replaces `allowed_tools` for that job with Copilot's full tool, path and URL permissions.
It is off by default. Only trusted clients and tasks should use it, especially with the unisolated host runtime.
It does not bypass Docker or OS restrictions, nor enable built-in MCPs disabled by RCA.
The installed Copilot CLI is checked for each requested flag before the job starts, including during `--dry-run`.
Upgrade both RCA endpoints before using the options; ordinary runs remain compatible with older servers.

## What exists in 3.0

One agent, GitHub Copilot CLI, behind two small interfaces:

| Piece | Where | Responsibility |
|---|---|---|
| `CodingAgent` | `server/agents.py` | Provider specifics: which options the CLI needs, how to build its arguments, how to ask whether it is usable (`check()`). `CopilotAgent` is the only implementation. |
| `ExecutionRuntime` | `server/runtime.py` | Where the process runs: `DockerRuntime` (default, isolated workspace copy) or `HostRuntime` (explicit opt-in, no isolation). |
| `JobManager` | `server/jobs.py` | One per project, one job at a time in each (a second `/run` for that project is refused while one is active; a shared `JobSlots` counter applies `max_concurrent_jobs` across projects): idempotency keys, log buffer, timeout, cancel, snapshot after the job. Knows nothing about Copilot flags. |
| `CapabilityService` | `server/capabilities.py` | Answers `GET /api/v1/capabilities` from `CodingAgent.check()`. |

## The route is already generic

```text
POST /api/v1/agents/{agent}/execute      start a job with that agent
GET  /api/v1/capabilities                what this server can do right now
```

`/api/v1/agents/copilot/execute` is simply the `copilot` case of the generic route, so existing clients keep
working. A name the server does not know is `404 {"detail": "unknown agent: NAME"}`; a known agent that is
switched off is `503`. The route chooses the agent and does nothing else provider-specific.

The client sends `--agent NAME` when given, and otherwise the `default_agent` the server reports in
`/capabilities` (`copilot` for a server older than 3.0 that does not report one).

## What `/capabilities` promises

- Authenticated. Never contains a path or a secret: the free-text `reason` an agent gives is stripped of the
  project and home directories and of the job token, collapsed to one line and cut at 300 characters.
- Per agent: `enabled`, `available`, `version` (just the number, `1.0.114`), `runtime`, `missing_flags`, `reason`.
  `available` means a job could start now, so it is also false when the Docker runtime has no
  `COPILOT_GITHUB_TOKEN`.
- Asking an agent runs its CLI, which takes seconds, so the answer is cached for 30 seconds.
  `?refresh=true` bypasses the cache; `/doctor` always uses it so a fix shows up immediately.
- `started_at` is when this server process started. Jobs live in memory, so job history begins empty at that moment.

## Why the interface is not redesigned yet

`CodingAgent` is shaped by runtime plumbing (`prepare` / `start` / `cancel` / `finish`), not by what a caller
wants to know (`is_available` / `execute` / `cancel`). `check()` was added now because diagnostics needed it, and
it was kept additive: a second adapter that only implements the four abstract methods still works, and its
`check()` falls back to `prepare()`.

The redesign is roadmap item R6 (3.5), done together with the Claude adapter so that two real implementations,
not one, decide the shape:

- `CodingAgent` becomes `is_available()`, `execute()`, `cancel()`, with the runtime as a collaborator.
- Configuration moves from `[copilot]` to `[agents.NAME]` with `[agents] default = "..."`; `[copilot]` keeps
  working with a deprecation warning.
- `GET /api/v1/agents` lists every agent's capability; `/capabilities` then carries a list built from it
  (it already is a list today, with one entry).
- `JobManager` stops assuming one agent: the job's agent name is chosen per request instead of being fixed at
  server start.

Until then, adding an agent means a new `CodingAgent` subclass, wiring it up in `server/cli.py`, and extending
the one name check in the route (`server/api.py`) and the capability list (`server/capabilities.py`). R6 removes
those three places.
