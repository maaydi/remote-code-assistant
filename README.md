# Remote Code Assistant

![version](https://img.shields.io/badge/version-3.0.0-blue)
![python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)

**Remote Code Assistant (RCA)** is a remote-development client. Version 3.0.0
currently transfers uncommitted Git working-tree changes from a remote machine
to your local clone. The remote side is read-only; neither side stages, commits,
or executes received code.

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
| `/exit` | Close the client |

Ctrl+C cancels the current command and returns to the prompt; EOF or `/exit`
closes the session.

### Planned commands

These are not available in version 3.0.0:

| Command | Status |
|---|---|
| `/copilot` | Planned; not yet implemented |

For automation, put connection options **before** the subcommand. The remote
project name is discovered automatically; an optional explicit name must match it:

```bash
rca --server http://localhost:8765 projects
rca --server http://localhost:8765 status
rca --server http://localhost:8765 fetch --dry-run
rca --server http://localhost:8765 fetch --yes
```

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
file. If none is found, legacy configuration discovery is used. Legacy
`[producer]` / `[consumer]` sections and environment variables remain readable
without rewriting them. Do not mix old and new names for one section.

## How synchronization works

1. The server inspects Git status and builds a consistent snapshot of modified,
   added, deleted, renamed, and optionally untracked files.
2. The client validates paths, checksums, file modes, and symlink targets.
3. It compares local content with the snapshot's base content to detect conflicts.
4. `/fetch` previews changes and asks for confirmation. `--dry-run` never writes;
   `--yes` bypasses confirmation, not conflict checks.
5. Application is transactional. `--force` backs up replaced files;
   `--skip-conflicts` applies only non-conflicting changes.

There is no continuous/background synchronization. Git index and HEAD are not
modified. Backups remain under the internal `.git/git-sync/backups` directory.
Different local and remote HEAD commits produce a warning; conflicts are still
evaluated per file.

## HTTP interface and safety

- `GET /health`: service health.
- `GET /api/v1/projects`: authenticated single-project discovery.
- `GET /api/v1/status`: authenticated working-tree status.
- `POST /api/v1/changes`: authenticated snapshot creation.
- `GET /api/v1/changes/{change_id}`: authenticated cached snapshot retrieval.

Status and snapshot requests carry the discovered name as a `project` query
parameter. The server rejects other names; there is no shared mutable selection
between clients. Existing synchronization HTTP endpoints remain compatible.

All data endpoints require the shared bearer token. The server limits request,
individual file, and total snapshot sizes. Only files reported by Git inside its
repository are read. Received paths cannot write into `.git` or traverse symlinked
directories; received code is never executed.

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
- `src/git_sync/`: internal synchronization engine, shared configuration and safety helpers.
- `tests/`: unit, integration, and real-server CLI tests using temporary repositories.

Symlink tests skip automatically when the OS does not permit symlink creation.
Additional remote-development features are planned with the same on-demand,
read-only-server security model. Contributions and feature requests are welcome.

## License

MIT.
