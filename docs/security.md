# Security model

Read this before exposing a server. To report a vulnerability privately, see [../SECURITY.md](../SECURITY.md).

## Who is trusted

RCA v5 separates access into `read`, `run`, and `checkpoint` [token scopes](operations.md#tokens-and-scopes).
Tokens can also be limited to named projects. The shared `RCA_TOKEN` grants every scope on every project.
A token with `run` access can start a coding agent with the permissions of the selected runtime, so grant
that scope only to clients you trust to run code in that environment.

## What the product guarantees

| Control | Where | Notes |
|---|---|---|
| Bearer token, compared in constant time, minimum 16 characters | `security/authentication.py` | Every data endpoint requires it, including `/api/v1/capabilities`. Only `/health` is open and reveals just the service name and versions. |
| The client never sends filesystem paths | API design | The server resolves everything from its own configuration. |
| Server writes stay inside its project | Docker result application, checkpoint | Paths are validated before anything is written. |
| Path validation on the client | `security/path_validator.py` | No traversal, no writes into `.git`, no traversal through symlinked directories, unsafe Windows names rejected. |
| Size limits | `server.max_request_bytes`, `max_file_bytes`, `max_total_bytes` | Bound request bodies, single files and total snapshot size. |
| Checksum-verified, conflict-aware, transactional apply | `sync/` | Backups go to `.git/rca/backups`; a failed step rolls back. Received code is never executed. |
| `/undo` | `sync/undo.py` | Runs through the same transactional applier from the backups of the last pull; refuses to overwrite files changed since (exit 4) unless forced, and every path in the record is validated like a pulled path. Local only. |
| `/diff` and the new endpoints | `server/api.py`, `sync/snapshot_service.py` | `GET /api/v1/changes/{id}/diff` and `GET /api/v1/jobs/{id}/stream` require the token like every data endpoint. The diff's `path` is only compared with the snapshot's own file names and is never resolved on disk. |
| Commit import | `server/api.py`, `git/history.py`, `sync/import_commits.py` | `GET /api/v1/commits/bundle` requires `read` and access to the selected project. It exports a bounded range from `HEAD`, with no client-supplied refs or paths. Cherry-picking uses Git's own safety checks, not the `/pull` snapshot applier. |
| Checkpoint guard | `server/commit.py` | The server re-checks its HEAD and changed files against the snapshot the client verified, and refuses while a job runs. Nothing is pushed. |
| No generic execution endpoint | API design | The only way to run a process is a job, whose command line is built by the server from fixed templates plus the prompt. |
| Child-process environment | `server/runtime.py` | `RCA_*` and `GIT_SYNC_*` are removed before an agent starts, so it cannot read the server token; `GIT_SYNC_*` is not a supported configuration prefix. |
| Token redaction | `server/jobs.py` | Captured job output and errors mask known server and provider credentials, including both `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` when set for an enabled Claude agent. |
| No native script wrappers on Windows | `server/runtime.py` | `.cmd`, `.bat` and `.ps1` executables are rejected so prompts are never interpreted by a shell. |
| Config files | `rca init` | Written readable by you only; `rca config`, logs and error text mask the token. |
| `/capabilities` text | `server/capabilities.py` | Reasons are stripped of project and home directories and known credentials, and cut at 300 characters. |

## What it does not protect against

Be explicit about these when deciding who may hold a token and where the server runs.

- **Plain HTTP exposes your code and the token** to anyone on the network path. Use HTTPS or an SSH tunnel
  outside a trusted network, and stop the server when it is not needed. `/doctor` warns about plain HTTP to a
  non-loopback host and about `--insecure`.
- **Docker is not a hardened multi-tenant sandbox.** The container has a read-only root, a non-root user, dropped
  capabilities, no privilege escalation and resource limits, but outbound and local network access are allowed,
  and the temporary workspace includes Git-ignored project files, which the agent can read. Protect host
  services, never expose the Docker API over TCP, and use a network firewall where needed. Only the active
  agent's credential (`COPILOT_GITHUB_TOKEN` for Copilot; `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` for
  Claude) is passed into the container.
- **Claude reads project-local configuration.** RCA does not use Claude's `--bare` mode, so Claude Code can read
  `.claude/` settings and `.mcp.json` from the workspace. For untrusted repositories, rely on Docker isolation,
  not the tool allowlist, and do not use host mode.
- **Host mode has no isolation.** The agent has the server account's files, credentials, Git metadata and
  network access, and can rewrite repository history. Use a dedicated non-administrator account, trusted
  clients and a restricted tool allowlist. Removing `RCA_*` from the environment does not protect credentials
  stored in files or the account profile.
- **Tool allowlists (`[agents.<name>].allowed_tools`) are not a security boundary.** They limit what the agent CLI asks
  permission for; an allowed shell command can start other commands. A client authorized to run jobs can use
  `--allow-all` to replace the allowlist for a job and approve all agent tools (`--allow-all` on Copilot;
  `--dangerously-skip-permissions` on Claude). On Claude, `--permission-prompts=none` automatically denies
  interactive approval prompts so unattended runs never hang. This does not remove Docker/OS restrictions, but
  is particularly dangerous in unisolated host mode.
- **Redaction is literal.** Encoded or transformed secrets (base64, split, reversed) in job output are not
  detected. Tests pin the literal behavior; this limitation is documented here. Secrets stored in browser or OS
  credential stores in host mode cannot be redacted reliably.
- **Agents and permitted tools may send project content over the network** (to the model provider, for example).
- **Ignored and sensitive files**: do not place server credentials, TLS keys or secrets inside the projects root.
  Keep server configuration, TLS, token and state files outside it (the server refuses state and token files
  inside it, and configuration and TLS files when agents are enabled).
- **Everything cloned into the projects root is served.** The operator controls exposure through that folder
  and `[server] exclude`. Discovery takes direct children only and never follows symlinks or Windows junctions,
  so a link cannot expose a folder outside the root. Project names from requests are checked against the project
  name pattern before any file system access and are only looked up among the discovered folders, never joined
  to a path. A request for an unknown name rescans the folder at most once a second.
- **A forced termination of the server** can leave a Docker container running; remove it with
  `docker rm -f rca-<job-id>`.
- **The prompt history file** (optional `[tui]` extra) stores what you type, prompts included, in the `history`
  file next to your client configuration (readable by you only where the OS supports it). Do not type secrets into
  prompts, or set `RCA_NO_HISTORY=1` to keep no history.
- **Several projects share one server account.** Project-limited tokens (`rca token create NAME --projects a,b`)
  keep a client away from the other projects' names, snapshots, jobs and commits (always 404, the same answer as
  for a project that does not exist, so a limited token cannot learn which other projects exist), but the projects
  run under the same OS account and the same Docker daemon: this is access control, not isolation between
  tenants. Do not expose repositories to one server that their readers should not share an account with. The
  API returns project names only, never server paths, and the client never sends paths.
- Parallel jobs (`execution.max_concurrent_jobs` above 1) need the Docker runtime; host mode refuses it.

## Hardening checklist

1. Generate the token with `rca init` (or any value of 16+ random characters) and pass it with `RCA_TOKEN`;
   rotate it on both machines if it may have leaked.
2. Serve over HTTPS (`rca server --tls-cert cert.pem --tls-key key.pem`; clients use `--ca-cert ca.pem`, and the
   certificate's subject alternative name must match the host) or tunnel with
   `ssh -L 8765:127.0.0.1:8765 user@remote-host` and keep the default `127.0.0.1` bind.
3. Prefer the Docker runtime; use host mode only for trusted clients on a dedicated account.
4. Keep `[agents.<name>].allowed_tools` as narrow as your work allows, and each agent's `max_timeout` low.
5. Run `rca doctor` after every change and read its warnings.
6. Keep the server and the CLI up to date on both machines (update the checkout and run `pip install -U .`, or
   install the newer wheel).
