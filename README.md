# Remote Code Assistant

![python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)

**Remote Code Assistant (RCA)** transfers uncommitted Git working-tree changes
from a remote machine to your local clone. Optionally, it can run Copilot CLI
in a Docker workspace or directly in the server repository, and `/commit` saves
fetched remote changes as a commit in the server repository (never pushed).
Synchronization and job orchestration do not stage or commit changes themselves;
a host-mode agent can modify Git metadata using the server account's permissions.

The standalone `git-sync` command has been removed. Use `rca` (or
`remote-code-assistant`) for all user operations; synchronization is available
through `/fetch`. The synchronization engine remains an internal implementation
detail of RCA.

## Installation

Both machines require Python 3.11 or newer and the `git` CLI in `PATH`.

```bash
pip install .
# For development:
pip install -e ".[dev]"
rca --version
```

`python -m remote_code_assistant` also works. For an offline machine, build wheels
on a connected machine with `pip wheel . -w dist`, copy them over, then install
with `pip install --no-index --find-links dist remote-code-assistant`.

## Quick start

Each server exposes **one Git repository**, identified by its Git root directory
name. Initialize and start the server on the remote machine:

```bash
rca init --project /opt/projects/my-app
# Use the generated token on both machines.
export RCA_TOKEN='<shared-token>'
rca server --host 0.0.0.0 --port 8765
```

On the local machine, enter the corresponding existing Git clone before
initializing (PowerShell example):

```powershell
Set-Location C:\dev\my-app
rca init --server-url http://192.168.1.100:8765 --token '<shared-token>'
rca
```

Client initialization does **not** need `--project`. It validates the local Git
repository, connects to the running server, discovers its project name, and saves
the local Git root and connection configuration. It does not clone a repository
or apply files. Authentication or discovery failures do not write configuration.
The local clone may have a different folder name from the server's project.

If connection settings are already provided by configuration or environment,
plain `rca init` is sufficient:

```powershell
$env:RCA_SERVER_URL = 'http://192.168.1.100:8765'
$env:RCA_TOKEN = '<shared-token>'
rca init
rca
```

The server's project is selected automatically on every client connection. The
first prompt already contains its name:

```text
my-app > /status
my-app > /help
my-app > /projects
Available projects:

  my-app
my-app > /fetch --dry-run
my-app > /fetch
Apply these changes? [y/N]: y
my-app > /exit
```

Use HTTP only on a trusted network or through an SSH tunnel. For HTTPS, the server
supports `--tls-cert` / `--tls-key`; clients support `--ca-cert`.

## Commands

| Command | Behavior |
|---|---|
| `/help [command]` | Usage, descriptions, and examples from registered command classes |
| `/projects` | List containing the server's single project name, never a remote filesystem path |
| `/cd [project]` | Disabled: prints a notice without changing the project or local destination |
| `/status [--no-untracked]` | Inspect remote working-tree changes |
| `/fetch [--dry-run] [--force \| --skip-conflicts] [--yes \| -y] [--no-untracked]` | Preview and apply checksum-verified, conflict-aware, transactional synchronization |
| `/commit -m "message" [--author "Name <email>"] [--yes \| -y]` | Commit already fetched remote changes in the server's local repository; never pushes |
| `/copilot --prompt "task" [--timeout seconds] [--model name] [--dry-run] [--idempotency-key key]` | Run or preview a remote Copilot job |
| `/jobs` | List jobs in the current server process |
| `/job <id>` | Reconnect to a job and replay its output |
| `/cancel <id>` | Request cancellation |
| `/exit` | Close the client |

Ctrl+C stops displaying a job and returns to the prompt; it does not cancel the
remote job. Use `/cancel <id>` to cancel it. EOF or `/exit` closes the session.

For automation, put connection options **before** the subcommand. The remote
project name is discovered automatically; an optional explicit name must match it:

```bash
rca --server http://localhost:8765 projects
rca --server http://localhost:8765 status
rca --server http://localhost:8765 fetch --dry-run
rca --server http://localhost:8765 fetch --yes
rca --server http://localhost:8765 copilot --prompt "Implement the next task" --dry-run
rca --server http://localhost:8765 commit -m "Implement the next task" --yes
```

### Saving remote work with `/commit`

The typical loop requires no SSH session on the server:

```text
my-app > /copilot --prompt "Implement the login page"
my-app > /fetch                  # review and copy the remote changes locally
my-app > /commit -m "Add login page"
```

`/commit` creates a commit in the server repository on its current branch and
never pushes. To guarantee you commit exactly what you reviewed:

- The client takes a fresh remote snapshot and refuses to continue unless every
  remote change is already present in the local project (run `/fetch` first).
- The server re-checks that its HEAD and changed files still match that snapshot,
  and rejects the commit if anything changed in between.
- Commits are rejected while a Copilot job is running, and no job can start while
  a commit is in progress.
- Only the verified paths are committed (`git commit --only`); files the
  synchronization could not transfer (listed as skipped) are not committed.

The server's Git identity is used by default. If none is configured, pass
`--author "Name <email>"` (used as both author and committer). Repository hooks
run normally; if a hook or Git rejects the commit, the verified paths remain
staged on the server and nothing is committed. The local clone is not committed:
its HEAD stays where it was and the fetched files remain local modifications.
Undo a remote commit with Git on the server (for example `git reset --soft HEAD~1`).

Use `RCA_TOKEN` for authentication. The local destination defaults to the current
directory when no `client.project` is configured. A root-level `--project` option
can override that local destination; it does not select a remote project.

## Configuration

`rca init` creates the user configuration:
`%APPDATA%\remote-code-assistant\config.toml` on Windows, or
`$XDG_CONFIG_HOME/remote-code-assistant/config.toml` (default
`~/.config/remote-code-assistant/config.toml`) elsewhere.

`rca init --local` writes `remote-code-assistant.toml` in the current directory;
`--path` chooses another location and `--force` permits replacement.
`rca config` displays effective configuration with the token masked.

```toml
[server]
project = "/opt/projects/my-app"
host = "127.0.0.1"
port = 8765

[client]
server_url = "http://192.168.1.100:8765"
project = "C:\\dev\\my-app"
timeout = 120.0
verify_tls = true

[security]
# Prefer RCA_TOKEN rather than storing or sharing this file.

[copilot]
enabled = false
runtime = "docker"
executable = "copilot"
image = "rca-copilot:latest"
timeout = 1800
max_timeout = 3600
allowed_tools = "write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)"
```

The server and client configurations normally live on different machines.
`server.project` is the remote repository; `client.project` is the local clone.
Client initialization leaves the server repository setting unchanged.
Client setup requires the server's shared token, not a newly generated token.
Server setup (without a server URL) generates a token if none is supplied.

Precedence: command options > `RCA_*` environment > legacy `GIT_SYNC_*`
environment > configuration > defaults. Supported variables include `RCA_TOKEN`,
`RCA_SERVER_URL`, `RCA_SERVER_HOST`, `RCA_SERVER_PORT`, `RCA_SERVER_PROJECT`,
`RCA_CLIENT_PROJECT`, and section/key names such as `RCA_CLIENT_TIMEOUT`.

Discovery checks `--config`, `RCA_CONFIG`, the local RCA file, then the user RCA
file. If none is found, the legacy locations are used (`GIT_SYNC_CONFIG`,
`./git-sync.toml`, the user `git-sync/config.toml`). Legacy `[producer]` /
`[consumer]` sections, the `producer_url` key and `GIT_SYNC_*` environment variables
remain readable without rewriting them, but each one that is used prints a
deprecation warning naming its replacement; support ends in 4.0. Do not mix old
and new names for one section.

## Remote Copilot

Execution is **disabled by default**. The server administrator chooses
`copilot.runtime = "docker"` (the default) or `"host"`; clients cannot select
the runtime in an execution request.

### Host runtime: browser and enterprise authentication

Host mode runs the installed CLI **directly in the server repository**, using
the server account's existing Copilot profile and OS credential store. Docker
and a personal access token are not required.

First log in interactively on the server, as the **same OS account** that will
run RCA, and complete the browser authentication:

```powershell
copilot login
$env:RCA_COPILOT_ENABLED = 'true'
$env:RCA_COPILOT_RUNTIME = 'host'
rca server --project C:\dev\my-app
```

On Linux, use `export RCA_COPILOT_ENABLED=true` and
`export RCA_COPILOT_RUNTIME=host` after logging in. Alternatively configure:

```toml
[copilot]
enabled = true
runtime = "host"
executable = "copilot"
```

`rca server --copilot-runtime host` overrides the configured runtime.
`--copilot-executable` or `RCA_COPILOT_EXECUTABLE` can select a native executable
by name or full path. Windows `.cmd`, `.bat`, and `.ps1` wrappers are rejected
to avoid shell interpretation of prompts; use the official native
`copilot.exe` or the native VS Code CLI shim.

RCA preserves `HOME`, `USERPROFILE`, `COPILOT_HOME`, and the account's
credential-store access. A Windows service or another OS account does not
automatically share an interactive user's login. Tokens in
`COPILOT_GITHUB_TOKEN`, `GH_TOKEN`, or `GITHUB_TOKEN` take precedence over cached
browser credentials; unset these in the server shell if browser login is
intended. Login and renewal are manual server-side operations, not HTTP
endpoints. An expired login or enterprise policy restriction is reported by
the CLI as a failed job.

**Host mode is not isolated.** Copilot and its tools have the server account's
filesystem, credentials, Git, and network permissions. Use a dedicated
non-administrator account, trusted clients, and a restricted tool allowlist.
RCA removes `RCA_*` and `GIT_SYNC_*` environment variables from the child
process, but this does not protect credentials stored in files or the account
profile. Browser/credential-store secrets cannot be redacted reliably.

Edits happen immediately in the repository, including ignored files; there is
no staging copy, conflict guard, transactional apply, or rollback. Git history
and linked worktrees are available. Partial edits remain after failure,
timeout, or cancellation. Job snapshots and explicit `/fetch` still work.
Workspace size limits and Docker resource limits do not apply in host mode.
Cancellation kills the process group on POSIX, or the process tree using
`taskkill /PID /T /F` on Windows while the parent is alive. Background or
detached processes, especially after the parent exits, can escape this cleanup;
host mode is not process containment.

### Docker runtime (default)

On the remote machine, install Docker with
a local Linux-container daemon and build the supplied image:

```bash
docker build -t rca-copilot:latest docker/copilot
```

The image installs Copilot CLI 1.0.114 using the official npm package. An
administrator can provide another trusted image via `copilot.image`; it must
contain `copilot` on `PATH`. RCA checks its `--version` and `--help` inside
Docker before every job and reports missing required flags. Docker Desktop on
Windows must use Linux containers. On Linux, run the server as a non-root user
who can access the local Docker daemon. Remote Docker daemons are rejected.

Enable the feature on the server and supply a fine-grained GitHub token with
the **Copilot Requests** permission through the server environment, not the
client or configuration file:

```powershell
$env:RCA_COPILOT_ENABLED = 'true'
$env:COPILOT_GITHUB_TOKEN = '<copilot-token>'
rca server --project C:\dev\my-app
```

For Linux use `export RCA_COPILOT_ENABLED=true` and
`export COPILOT_GITHUB_TOKEN='<copilot-token>'`. Keep server configuration and
TLS files outside the project. A GitHub Copilot subscription is required. See GitHub's
[installation](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/install-copilot-cli)
and [authentication](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)
guides for Copilot CLI.

From the client, try `/copilot --prompt "Inspect the project" --dry-run` first.
The dry run verifies CLI capabilities but does not execute the prompt or need a
Copilot token. Remove `--dry-run` to run a task. Output is displayed as it
arrives; `/job <id>` reconnects and replays output. The printed request key can
be supplied as `--idempotency-key` when retrying an uncertain submission.
Jobs, keys, and logs are in memory until the server restarts; the default limit
is 1,000 jobs per server run. Snapshots use the existing bounded TTL cache.
The execution timeout starts when the process is launched; capability
inspection and workspace preparation can take additional time.

The server runs one job per project at a time. In Docker mode it copies the project into a
temporary workspace, excluding `.git`, and runs Copilot there with a read-only
container root, a non-root user, dropped capabilities, and no privilege
escalation. Git metadata is unavailable in the workspace; commands requiring
Git history or index access will not work there. Repositories whose Git
metadata is outside the project directory (such as linked worktrees) are not
supported for execution, and hard-linked project files are rejected. After the process ends,
Git-ignored changes are discarded and other changes are checked against the
original project state and applied transactionally. A concurrent change to an
affected file detected before application causes the whole application to fail.
Avoid concurrent writers while results are being applied. Partial edits from a
cancelled or failed job may still be applied and are visible via `/fetch`.
No changes are fetched to the local machine automatically.

The administrator can set `copilot.allowed_tools` to a comma-separated list of
Copilot permission rules and configure `timeout`, `max_timeout`,
`max_output_bytes`, `max_file_bytes`, `max_workspace_bytes`, and `max_jobs` in
`[copilot]` (or use corresponding `RCA_COPILOT_*` variables). Workspace limits
apply only to Docker and are checked when preparing and collecting the
workspace, not a live disk quota.
Output beyond the limit is truncated. CLI permission rules are not a security
boundary: an allowed shell command may launch other commands.

**Security:** the temporary workspace includes ignored project files, which the
agent can read. Do not place server credentials or sensitive files in the
project. Copilot and permitted tools may send project content over the network.
Only the Copilot token is passed to the container; literal occurrences of that
token are redacted from captured output, but encoded or transformed secrets
cannot be reliably redacted. The Docker network allows outbound and local
network access; protect host services, never expose the Docker API over TCP, and
use an external network firewall where needed. Docker alone is not a hardened
multi-tenant sandbox. A forced server termination can leave a container running;
stop the corresponding `rca-<job-id>` container manually.

## How synchronization works

1. The server inspects Git status and builds a consistent snapshot of modified,
   added, deleted, renamed, and optionally untracked files.
2. The client validates paths, checksums, file modes, and symlink targets.
3. It compares local content with the snapshot's base content to detect conflicts.
4. `/fetch` previews changes and asks for confirmation. `--dry-run` never writes;
   `--yes` bypasses confirmation, not conflict checks.
5. Application is transactional. `--force` backs up replaced files;
   `--skip-conflicts` applies only non-conflicting changes.

There is no continuous/background synchronization. `/fetch` never modifies the
local Git index or HEAD; only `/commit` writes to the server repository's index
and history. Backups are written to `.git/rca/backups` (releases before 3.0 used
`.git/git-sync/backups`; backups already there are left untouched).
Different local and remote HEAD commits produce a warning; conflicts are still
evaluated per file.

## HTTP interface and safety

- `GET /health`: service health.
- `GET /api/v1/projects`: authenticated single-project discovery.
- `GET /api/v1/status`: authenticated working-tree status.
- `POST /api/v1/changes`: authenticated snapshot creation.
- `GET /api/v1/changes/{change_id}`: authenticated cached snapshot retrieval.
- `POST /api/v1/agents/copilot/execute`: create an idempotent agent job.
- `GET /api/v1/jobs`, `GET /api/v1/jobs/{job_id}`: list or inspect jobs.
- `GET /api/v1/jobs/{job_id}/logs?offset=N`: replay or poll output.
- `POST /api/v1/jobs/{job_id}/cancel`: request cancellation.
- `POST /api/v1/commit`: commit a verified set of changed files on the server
  (409 if the working tree changed since the snapshot or a job is running).

Status and snapshot requests carry the discovered name as a `project` query
parameter. The server rejects other names; there is no shared mutable selection
between clients. Existing synchronization HTTP endpoints remain compatible.

All data endpoints require the shared bearer token. The server limits request,
individual file, and total snapshot sizes. Synchronization reads only files
reported by Git inside its repository. Received paths cannot write into `.git`
or traverse symlinked directories; synchronization never executes received code.

Plain HTTP exposes code and tokens to anyone on the network path. Prefer HTTPS
or an SSH tunnel, stop the server when not needed, and rotate exposed tokens on
both machines.

## Platform behavior and limitations

- Paths on the wire are relative to the Git root, with `/` separators.
- Conflict detection uses Git clean filters to account for CRLF checkouts.
  Received files are written byte-for-byte.
- Executable modes are applied on POSIX; Windows keeps Git's tracked mode.
- Symlinks are created when permitted, otherwise link text is written with a warning.
- Unsafe Windows names are rejected; case-only renames are supported.
- Snapshots are JSON with base64 content held in memory, not intended for multi-GiB transfers.
- Submodules, nested repositories, and Git LFS objects are not expanded.
- Partial/hunk merging, timestamps, and permissions other than the executable bit
  are not transferred.

## Troubleshooting

| Symptom | Fix |
|---|---|
| Cannot reach server | Check bind address, URL, port, and firewall; try `curl http://HOST:8765/health`. |
| Server rejected the token | Set the same `RCA_TOKEN` on both machines. |
| Server URL is not configured | Set `RCA_SERVER_URL` or run `rca init --server-url URL --token TOKEN`. |
| Not inside a Git working tree | Enter your existing local clone before client initialization or `/fetch`. |
| Conflicts / nothing applied | Commit or stash local edits, or choose `/fetch --skip-conflicts` or `/fetch --force`. |
| Server working tree kept changing | Wait for writers/builds to finish or ignore generated files. |
| Snapshot exceeds limits | Adjust `server.max_file_bytes` / `server.max_total_bytes`, or ignore large generated files. |
| HTTPS certificate errors | Supply the server CA certificate with `--ca-cert`; its SAN must match the host. |

## Extending commands

Subclass `Command`, implement `command()`, `documentation()`, and
`execute(context, arguments)`, then register an instance in `default_registry()`.
Dispatch and `/help` use the registry automatically.

`is_enabled()` defaults to `True`. Override it to disable a command;
the registry calls `on_disable(context, arguments)` instead of `execute`.
The default disable hook prints a notice. `/cd` overrides both hooks to explain
automatic server project selection.

## Development

```bash
pip install -e ".[dev]"
python -m pytest
```

- `src/remote_code_assistant/client/`: HTTP connection, session metadata, REPL, commands.
- `src/remote_code_assistant/server/`: server CLI and single-project API.
- `src/remote_code_assistant/sync/`, `git/`, `domain/`, `security/`: the synchronization engine
  (snapshots, conflict detection, transactional apply), the Git wrapper, shared models and safety helpers.
- `src/remote_code_assistant/config/`: configuration models, loading and legacy-name compatibility.
- `tests/`: unit, integration, and real-server CLI tests using temporary repositories.

Symlink tests skip automatically when the OS does not permit symlink creation.
Copilot execution is opt-in and has a different security model from read-only
synchronization. Contributions and feature requests are welcome.

## License

MIT.
