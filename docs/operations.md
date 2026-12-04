# Operating RCA as a service (3.3)

## Persistence

Jobs and their logs survive a restart. State lives outside the served project:

- default: `%LOCALAPPDATA%\remote-code-assistant\state\<project>` (Windows) or
  `$XDG_STATE_HOME/remote-code-assistant/<project>` (default `~/.local/state`);
- override with `rca server --state-dir DIR` or `[server] state_dir`;
- layout: `jobs.jsonl` (append-only, last record per job wins) and `logs/<job-id>.log`.

The prompt is never stored, only a SHA-256 digest used for idempotency. Logs are redacted
before they are written. Jobs that were still running when the server stopped come back
as `failed` with the error `INTERRUPTED`. Job changes (`/pull --job`) are not kept across a restart.

`[server]` settings: `persist` (default `true`), `retention_days` (default 30),
`audit_log` (default `true`), `rate_limit_per_minute` (default 600, `0` disables).
Jobs older than the retention, or beyond the history limit, are removed at start-up and
when the history is full. The state directory and token file must not be inside the served project.

## Tokens and scopes

`RCA_TOKEN` keeps working and grants every scope. For finer control use a token file
(`[security] tokens_file`, `--tokens-file`, default `~/.config/remote-code-assistant/tokens.json`):

```
rca token create ci --scopes read,run
rca token rotate ci
rca token revoke ci
rca token list
```

Scopes: `read` (projects, capabilities, jobs, sync, changes), `run` (execute, cancel),
`checkpoint` (checkpoint, commit). Scopes are independent. Secrets are shown once, only
on create or rotate; the file holds SHA-256 digests (mode 0600). The server re-reads the
file when it changes, so create, rotate and revoke need no restart. Missing scope gives 403.

## Audit log

`audit.jsonl` in the state dir records every `/api/*` call: `ts`, `actor` (token name),
`client`, `method`, `path` (no query string), `status`, `ms`. No request or response
content is logged. It rotates at 10 MiB to `audit.jsonl.1`.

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
