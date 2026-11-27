# Agents: how the server runs a coding agent

This is a design note. Setup instructions (Docker image, host mode, credentials) move here from the README
in the documentation phase of 3.0.

## What exists in 3.0

One agent, GitHub Copilot CLI, behind two small interfaces:

| Piece | Where | Responsibility |
|---|---|---|
| `CodingAgent` | `server/agents.py` | Provider specifics: which options the CLI needs, how to build its arguments, how to ask whether it is usable (`check()`). `CopilotAgent` is the only implementation. |
| `ExecutionRuntime` | `server/runtime.py` | Where the process runs: `DockerRuntime` (default, isolated workspace copy) or `HostRuntime` (explicit opt-in, no isolation). |
| `JobManager` | `server/jobs.py` | One job at a time per server: idempotency keys, log buffer, timeout, cancel, snapshot after the job. Knows nothing about Copilot flags. |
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
