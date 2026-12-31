# Operating RCA v5 as a service

## Persistence

Jobs and their logs survive a restart. State lives outside the projects root, and each project keeps its own
jobs and logs:

- no `state_dir`: each project uses `%LOCALAPPDATA%\remote-code-assistant\<project>-<hash>` on Windows or
  `$XDG_STATE_HOME/remote-code-assistant/<project>-<hash>` on Linux and macOS (`XDG_STATE_HOME` defaults to
  `~/.local/state`); the hash comes from the resolved repository path. This is the folder a 4.x single-project
  server used, so the history survives the upgrade. The audit log goes to a `server-<hash>` folder next to them,
  keyed by the projects root;
- with `rca server --state-dir DIR` or `[server] state_dir`: `<state_dir>/projects/<name>/` per project, and
  `<state_dir>/audit.jsonl` for the server;
- layout of a project folder: `jobs.jsonl` (append-only, last record per job wins) and `logs/<job-id>.log`.

A project's folder is created the first time the project is used. Renaming a repository folder makes it a new
project with a new history.

The prompt is never stored, only a SHA-256 digest used for idempotency. Logs are redacted
before they are written. Jobs that were still running when the server stopped come back
as `failed` with the error `INTERRUPTED`. Job changes (`/pull --job`) are not kept across a restart.

`[server]` settings: `persist` (default `true`), `retention_days` (default 30),
`audit_log` (default `true`), `rate_limit_per_minute` (default 600, `0` disables).
Jobs older than the retention, or beyond the history limit, are removed at start-up and
when the history is full. The state directory and token file must not be inside the projects root.

## Tokens and scopes

`RCA_TOKEN` keeps working and grants every scope. For finer control use a token file
(`[security] tokens_file`, `--tokens-file`, default `~/.config/remote-code-assistant/tokens.json`):

```
rca token create ci --scopes read,run
rca token create web-ci --scopes read,run --projects my-web
rca token rotate ci
rca token revoke ci
rca token list
```

Scopes: `read` (projects, capabilities, jobs, sync, changes, recent Git commits), `run` (execute, cancel),
`checkpoint` (checkpoint, commit). Scopes are independent. Secrets are shown once, only
on create or rotate; the file holds SHA-256 digests (mode 0600). The server re-reads the
file when it changes, so create, rotate and revoke need no restart. Missing scope gives 403.

`--projects` limits a token to the named projects; without it the token reaches all of them, as does `RCA_TOKEN`.
A limited token sees only its projects in `/ls`, and the others answer 404 like projects that do not exist.
The names need not exist yet: a project cloned into the projects root later is covered. Rotating keeps the
projects. `rca token list` shows them.

## Projects

Set `[server] projects_root` (or `rca server --projects-root PATH`): every Git repository directly inside it is a
project named after its folder, found while the server runs, with no restart needed after a clone. Hide folders
with `[server] exclude = ["glob", ...]`. See [Projects](../README.md#projects).
Each project has its own job lock; `[execution] max_concurrent_jobs` (default 1) bounds jobs running at once across
projects and may exceed 1 only when all enabled agents use the Docker runtime. A job refused because the limit is used up
answers 409. `/info` shows the limit as `N jobs at once`.

## Several agents

Configure `[agents.<name>]` entries or `[execution].enabled_agents` (and optionally `[execution].default_agent`)
as described in [Configuring agents](agents.md#configuring-agents).
Copilot (`copilot`) and Claude (`claude`) are built-in adapters; additional providers require registered
factories before startup.
Every project gets its own adapters and runtimes. Jobs of different providers share that project's history,
idempotency keys and single-job lock, plus the server-wide concurrency limit. Changing providers does not
bypass a running job or repository operation.

Set `COPILOT_GITHUB_TOKEN` for Docker Copilot and `ANTHROPIC_API_KEY` (or `CLAUDE_CODE_OAUTH_TOKEN`) for Docker
Claude; other registered providers receive `<PROVIDER>_TOKEN`.
Each provider implements its own authentication/CLI behavior. Disabled entries are not initialized.
The configured agent listing requires `read` scope and project access and never runs a CLI.
Capabilities probe enabled adapters only and cache each result for 30 seconds; refresh after fixing a CLI.
Server configuration and TLS files must remain outside **every** served project whenever execution is enabled.
Prefer isolated containers or separate VMs/accounts; host execution exposes the server account's resources.

## Audit log

`audit.jsonl` in the state dir records every `/api/*` call: `ts`, `actor` (token name),
`client`, `method`, `path` (no query string), `project` (`-` when the call names none), `status`, `ms`. No request
or response content is logged. It rotates at 10 MiB to `audit.jsonl.1`.

## Rate limiting

Each token is limited to `rate_limit_per_minute` requests per minute (429 with `Retry-After`).
Ten failed authentications from one address lock that address out for the window.
`/health` is not limited.

## Notifications

```toml
[notifications]
webhook_url = "https://example.com/hook"   # JSON POST
ntfy_url = "https://ntfy.sh/my-topic"      # plain-text body
timeout = 5
```

Sent when a job finishes. The webhook body has `event`, `project`, `job_id`, `agent`,
`status`, `exit_code`, `files_changed`, `duration_seconds`, `error`. No prompt or output is sent.
Failures are logged without the URL and never affect the job.

## Running as a service

Linux (systemd): copy `docs/rca-server.service` to `/etc/systemd/system/`, edit the
user and project path, put `RCA_TOKEN=...` (or use a token file) in
`/etc/rca/environment` (mode 0600), then `systemctl enable --now rca-server`.

Windows: `docs/install-windows-service.ps1` registers the server with NSSM when it is
installed, otherwise as a Scheduled Task at start-up. These scripts have not been
exercised on a real service manager in the development environment; review before use.
