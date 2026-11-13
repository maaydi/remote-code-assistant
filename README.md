# Remote Code Assistant

![version](https://img.shields.io/badge/version-2.0.0-blue)
![python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)

**Remote Code Assistant** is a toolkit for developers who write, test, and fix code on
remote machines (test benches, lab servers, VMs, customer environments) that cannot reach
their Git hosting or should not hold credentials. It brings the work done on those
machines safely back to the developer's local workstation.

The project grows feature by feature. Each version adds a new capability on top of the
same security model: explicit, on-demand operations, a read-only remote side, token
authentication, and validation of everything received.

## Features

| Feature | Status | Since |
|---|---|---|
| **Interactive Git client** (`remote-code-assistant` / `rca`), server interface, and extensible slash commands | Available | 2.0 |
| **Git File Synchronizer** (`git-sync`): pull uncommitted working-tree changes from a remote machine into your local clone | ✅ Available | 1.0 |
| More remote-development features | 🗺️ Planned | next versions, see [Roadmap](#roadmap) |

---

## RCA interface (v2)

Install on both machines with `pip install .` (or `pip install -e ".[dev]"`).
`remote-code-assistant` and `rca` are equivalent; `python -m remote_code_assistant`
also works. This release migrates **Git synchronization only**: no Copilot,
agent execution, or job commands are implemented.

Each server exposes **one repository**, identified by its Git root directory name.
Start the remote server:

```bash
rca --version
rca init --project /opt/projects/my-app
# Use the generated token on both machines.
export RCA_TOKEN='<shared-token>'
rca server --host 0.0.0.0 --port 8765
```

On the local machine (PowerShell example):

```powershell
rca init --server-url http://192.168.1.100:8765 --project C:\dev\my-app --token '<shared-token>'
$env:RCA_TOKEN = '<shared-token>'
rca
```

Use HTTP only on a trusted network or through an SSH tunnel; `rca server` also
supports `--tls-cert` / `--tls-key`, and clients support `--ca-cert`.

```text
> /help
> /projects
> /cd my-app
my-app > /status
my-app > /fetch --dry-run
my-app > /fetch
Apply these changes? [y/N]: y
my-app > /exit
```

Commands:

| Command | Behavior |
|---|---|
| `/help [command]` | Usage, descriptions, and examples from the registered command classes |
| `/projects` | Discover the server's project name; never exposes a remote filesystem path |
| `/cd <project>` | Select that project, validate the configured local Git repository, and save the name in session metadata |
| `/status [--no-untracked]` | Inspect remote working-tree changes |
| `/fetch [--dry-run] [--force \| --skip-conflicts] [--yes \| -y] [--no-untracked]` | Preview and apply the existing checksum-verified, conflict-aware, transactional synchronization |
| `/exit` | Close the client |

Quote project names containing spaces: `/cd "my app"`. `/cd` is not a filesystem
shell command and cannot select arbitrary remote paths. With one project per server,
`client.project` is the corresponding local repository; it defaults to the current
directory. A missing or invalid local repository is reported before selection.
The selection lives for the client session and travels as a `project` query parameter
on status/snapshot requests. The server validates it against its exposed repository;
there is no shared mutable "active project" across clients. Ctrl+C cancels the current
command and returns to the prompt; EOF or `/exit` closes it.

For automation, put connection options **before** the subcommand:

```bash
rca --server http://localhost:8765 --project ./my-app projects
rca --server http://localhost:8765 --project ./my-app status my-app
rca --server http://localhost:8765 --project ./my-app fetch my-app --dry-run
rca --server http://localhost:8765 --project ./my-app fetch my-app --yes
```

### RCA configuration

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

Precedence: command options > `RCA_*` environment > legacy `GIT_SYNC_*`
environment > configuration > defaults. Use `RCA_TOKEN`, `RCA_SERVER_URL`,
`RCA_SERVER_HOST`, `RCA_SERVER_PORT`, `RCA_SERVER_PROJECT`,
`RCA_CLIENT_PROJECT`, or section/key names such as `RCA_CLIENT_TIMEOUT`.
Discovery checks `--config`, `RCA_CONFIG`, the local RCA file, then the user RCA file.
If none is found, the existing Git sync configuration discovery is used.
Legacy `[producer]` / `[consumer]` sections and environment variables remain
readable by RCA without rewriting them. Do not mix old and new names for one section.

### Command extension structure

- `src/remote_code_assistant/server/`: server command and HTTP project interface.
- `src/remote_code_assistant/client/`: session metadata, HTTP client, and REPL.
- `src/remote_code_assistant/client/commands/`: one strategy class per slash command.
- `src/git_sync/`: retained synchronization engine and backward-compatible CLI.

To extend the client, subclass `Command` and implement `command()`,
`documentation()`, and `execute(context, arguments)`. Register an instance in
`default_registry()`. Dispatch and `/help` then use that registration automatically;
no separate help text or dispatcher branch is needed.

The existing `git-sync` executable, module, configuration, and HTTP sync endpoints
remain supported. Existing clients can synchronize from an RCA server. The new RCA
client requires an RCA server for project discovery; a v1 server does not implement it.
The remainder of this document is the legacy Git sync reference.

---

# Git File Synchronizer (`git-sync`) — v1.0

Copy uncommitted Git working-tree changes from a **remote test machine** to your
**local development machine** over HTTP — without Git remotes, SSH, SCP, or credentials
on the test machine. You then review the changes locally with `git diff` and commit
them as usual.

```
 remote test machine                         local dev machine
┌───────────────────────────┐   HTTP(S) +   ┌────────────────────────────┐
│ git-sync producer         │  bearer token │ git-sync pull              │
│  ├─ git status/ls-tree    │ ◀──────────── │  ├─ validate paths & sums  │
│  ├─ consistent snapshot   │ ────────────▶ │  ├─ detect conflicts       │
│  └─ read-only, never      │   change set  │  ├─ preview + confirm      │
│     commits or writes     │   (JSON)      │  └─ transactional apply    │
└───────────────────────────┘               └────────────────────────────┘
```

Sync only happens when you ask for it. Nothing runs continuously in the background.
The consumer never runs any code it receives and never stages or commits anything.

---

## Contents

1. [Installation](#installation)
2. [Quick start](#quick-start)
3. [Configuration](#configuration)
4. [CLI reference](#cli-reference)
5. [How synchronisation works](#how-synchronisation-works)
6. [REST API](#rest-api)
7. [Authentication and network configuration](#authentication-and-network-configuration)
8. [Windows and Linux compatibility](#windows-and-linux-compatibility)
9. [Troubleshooting](#troubleshooting)
10. [Security considerations](#security-considerations)
11. [Development and tests](#development-and-tests)
12. [Known limitations](#known-limitations)
13. [Roadmap](#roadmap)
14. [Contributing](#contributing)
15. [License](#license)

---

## Installation

Requirements on **both** machines: Python ≥ 3.11 and the `git` CLI in `PATH`.

```bash
# from a checkout of this repository
python -m venv .venv
# Linux/macOS:  source .venv/bin/activate
# Windows:      .venv\Scripts\activate
pip install .            # or: pip install -e ".[dev]" for development
rca --version
```

If the test machine has no Internet access, build a wheel on a connected machine and
copy it over together with its dependencies:

```bash
pip wheel . -w dist/          # produces remote_code_assistant and dependency wheels
# copy dist/ to the test machine, then:
pip install --no-index --find-links dist/ remote-code-assistant
```

`python -m git_sync ...` works as well as the `git-sync` command.

---

## Quick start

Example setup:

| | Machine | Project | Address |
|---|---|---|---|
| Producer | remote test machine | `/opt/projects/my-app` | `192.168.1.100:8765` |
| Consumer | local dev machine | `C:/dev/my-app` | — |

**1. Generate a shared token (once).** Run this on either machine and copy the token to the other one:

```bash
git-sync init            # writes the user config file and prints a new random token
```

**2. Start the producer on the test machine:**

```bash
export GIT_SYNC_TOKEN='<token>'
git-sync producer --project /opt/projects/my-app --host 0.0.0.0 --port 8765
```

**3. Connect the consumer on your machine** (checks the connection and saves the settings):

```powershell
$env:GIT_SYNC_TOKEN = '<token>'
git-sync consumer --project C:/dev/my-app --producer http://192.168.1.100:8765
```

**4. Pull the changes:**

```text
> git-sync pull
Changes available from producer:

M  src/services/user_service.py
A  src/utils/validation.py
D  src/legacy/old_service.py
R  src/api/old_route.py -> src/api/new_route.py

Total: 4 files (3.2 KiB)

Apply these changes? [y/N]: y

Successfully synchronized 4 files.

Modified: 1
Added:    1
Deleted:  1
Renamed:  1

Backup of replaced files: C:\dev\my-app\.git\git-sync\backups\20261112T100000123456Z-3f1c2a9b

Your local Git working tree is ready for review.
```

**5. Review and commit as usual:**

```bash
git status
git diff
git add .
git commit -m "Apply remote test machine fixes"
```

`git-sync consumer pull` is the same as `git-sync pull`. Options can be given to either level, for example:
`git-sync consumer --producer http://host:8765 pull --dry-run`.

---

## Configuration

Every setting can come from four sources. Higher sources override lower ones:

1. **Command-line options**
2. **Environment variables**
3. **Configuration file**
4. **Built-in defaults**

You don't need a configuration file if you pass every option on the command line.

### Configuration file discovery

The first file found is used:

1. `--config PATH`
2. `$GIT_SYNC_CONFIG`
3. `./git-sync.toml` in the current directory
4. The user configuration file:
   * Linux/macOS: `$XDG_CONFIG_HOME/git-sync/config.toml` (default `~/.config/git-sync/config.toml`)
   * Windows: `%APPDATA%\git-sync\config.toml`

### File format

```toml
[producer]
host = "0.0.0.0"                 # default "127.0.0.1" (local only)
port = 8765
project = "/opt/projects/my-app" # default: current directory
# tls_cert = "/etc/git-sync/cert.pem"
# tls_key  = "/etc/git-sync/key.pem"
max_request_bytes = 1048576      # max request body accepted by the API (1 MiB)
max_file_bytes = 104857600       # larger files are skipped and reported (100 MiB)
max_total_bytes = 1073741824     # max total size of one change set (1 GiB)
cache_ttl_seconds = 600          # how long change sets stay retrievable by id

[consumer]
producer_url = "http://192.168.1.100:8765"
project = "C:/dev/my-app"        # default: current directory
timeout = 120                    # seconds
# ca_cert = "C:/certs/producer-ca.pem"   # verify a self-signed HTTPS producer
verify_tls = true

[security]
token = "change-me-to-a-long-random-value"
```

Unknown sections or keys are rejected, so typos don't go unnoticed. On Linux, files
written by `git-sync` are created with mode `0600` because they contain the token.

### Environment variables

Every key maps to `GIT_SYNC_<SECTION>_<KEY>`, for example `GIT_SYNC_PRODUCER_PORT=9000`
or `GIT_SYNC_CONSUMER_TIMEOUT=300`. There are also two shortcuts:

| Variable | Equivalent |
|---|---|
| `GIT_SYNC_TOKEN` | `security.token` |
| `GIT_SYNC_PRODUCER_URL` | `consumer.producer_url` |
| `GIT_SYNC_CONFIG` | path of the configuration file |

`git-sync config show` prints the effective configuration (with the token masked) and the file it was loaded from.

---

## CLI reference

| Command | Purpose |
|---|---|
| `git-sync producer [--project P] [--host H] [--port N] [--token T] [--tls-cert C --tls-key K] [--max-*-bytes N]` | Start the producer server on the test machine. |
| `git-sync consumer --project P --producer URL [--token T] [--no-save]` | Check the connection and token, show the number of pending changes, and save the producer URL and project (and the token, if given with `--token`) in the configuration file. |
| `git-sync pull [--dry-run] [-y] [--force \| --skip-conflicts] [--no-untracked]` | Fetch, preview, confirm, and apply the changes. |
| `git-sync consumer pull ...` | Same as `git-sync pull`. |
| `git-sync status` / `git-sync consumer status` | List the changes pending on the producer. Nothing is transferred or written. |
| `git-sync config show [--show-token]` | Show the effective configuration. |
| `git-sync init [--local \| --path P] [--producer-url U] [--project P] [--host H] [--port N] [--force]` | Create a configuration file with a new random token. |

Consumer commands also accept `--config`, `--ca-cert`, `--insecure`, and `--timeout`.

### Exit codes

| Code | Meaning |
|---|---|
| 0 | Success. Also used for dry runs and when there is nothing to do. |
| 1 | Generic error, or the user declined the confirmation. |
| 2 | Invalid configuration or usage. |
| 3 | Conflicts with local modifications. Nothing was applied. |
| 4 | Producer unreachable, authentication failed, or the producer reported an error. |

### Conflict strategies

| Option | Behaviour |
|---|---|
| *(default)* | If any file conflicts, **nothing** is applied. The conflicts are listed and the command exits with code 3. |
| `--skip-conflicts` | Apply all non-conflicting changes and leave conflicting files untouched (they are listed). |
| `--force` | Overwrite local modifications. A warning is shown, and the overwritten files are kept in the backup directory. |

---

## How synchronisation works

### Change detection (producer)

The producer runs read-only Git commands:

* `git --no-optional-locks status --porcelain=v1 -z --untracked-files=all` lists staged, unstaged, and untracked changes.
  The output is NUL-separated, so file names with spaces, quotes, Unicode, or even newlines are handled correctly.
  `--no-optional-locks` ensures the producer never rewrites the index.
* `git ls-tree -r -z HEAD` provides the base version (mode + blob id) of each path.
* `git hash-object --stdin-paths` computes the blob id of the working-tree content *with* Git filters applied (line endings, `.gitattributes`).

Each path is then classified by comparing **HEAD** with the **working tree**. The staging
area only tells the producer which paths to look at. This means staged-only changes,
staged + unstaged changes to the same file, and files modified several times are all
reported correctly, and the transmitted content is always the current working-tree content.

| Situation | Operation | Consumer action |
|---|---|---|
| at HEAD and on disk, content or mode differs | `M` modified | replace content |
| not at HEAD, on disk (tracked or untracked) | `A` added | create file |
| at HEAD, not on disk | `D` deleted | delete file |
| staged rename, or an unstaged move with identical content | `R` renamed | delete old, create new |
| staged copy (`C` status) | `C` copied | create destination |
| changed in the index but identical to HEAD on disk | — | not transmitted |

For every file the change set includes: the relative path, operation, old path
(renames/copies), Git mode (`100644`, `100755`, `120000`), size, SHA-256, the new blob id
(`oid`), the base blob id at HEAD (`base_oid`), and the content (base64, binary-safe).
An empty file is sent with `size: 0` and `content: ""`. A deleted file has no content,
so the two cases can't be confused.

Files that cannot be transferred are listed under `skipped` with a reason, and the
consumer always displays them. This covers submodules, nested repositories, files above
`max_file_bytes`, symlinks pointing outside the repository, and non-UTF-8 file names.

### Consistent snapshot (producer)

1. Record a fingerprint of the repository (HEAD commit + raw porcelain status).
2. Classify the changes, then read and checksum the files.
3. Take the fingerprint again **and re-read every collected file**. If anything changed
   (an editor saved, a commit happened, a file appeared), discard the attempt and retry
   (3 attempts). If the tree is still changing after that, the API returns
   **409 Conflict** and asks you to retry.

### Safe application (consumer)

1. Download the complete change set.
2. Validate **every** path before touching the disk. Absolute paths, drive letters, `..`,
   empty segments, backslashes, NUL bytes, anything inside `.git`, and (on Windows)
   reserved names such as `CON` or `aux.txt` and invalid characters are all rejected.
   Existing intermediate directories that are symbolic links are rejected as well.
   Symlink entries must point inside the project.
3. Verify the size and SHA-256 of every file.
4. Detect conflicts: compute the blob id of each local file with `git hash-object`
   (respecting your local `core.autocrlf`) and compare it with the producer's
   `base_oid` and `oid`:
   * local == base → pristine, safe to apply
   * local == new → already in sync, nothing to do (so `pull` can be repeated safely)
   * otherwise → conflict (local edit, local deletion, file created on both sides, or a directory in the way)
5. Show the preview and ask for confirmation (or stop here with `--dry-run`).
6. Apply transactionally, using `<git-dir>/git-sync/backups/<timestamp>-<id>/`:
   * stage every new file content there, then re-verify its checksum,
   * back up each original file before changing it,
   * delete first, then move the new files into place with `os.replace` (atomic per file),
   * if **any** step fails, every touched path is restored and newly created directories are removed.
7. Report the result. If original files were replaced, the backup directory is kept
   (the last 10 are retained) and printed, so even a `--force` can be undone by hand.
   The backup lives inside `.git`, so `git status` never shows it.

---

## REST API

All endpoints except `/health` require `Authorization: Bearer <token>`. The OpenAPI and
docs endpoints are disabled so the API isn't advertised to unauthenticated clients.

| Method & path | Description |
|---|---|
| `GET /health` | `{"status":"ok","service":"git-sync-producer","version":"1.0.0","api_version":"v1"}`. No repository information. |
| `GET /api/v1/status?include_untracked=true` | Summary of pending changes, without file contents. |
| `POST /api/v1/changes` | Body (optional): `{"include_untracked": true}`. Creates a consistent snapshot and returns it with contents. The snapshot is cached for `cache_ttl_seconds`. |
| `GET /api/v1/changes/{change_id}` | Fetch a cached change set again (404 once expired). |

Error codes: `401` invalid or missing token, `409` working tree changed during the snapshot,
`413` request body or change set too large, `422` invalid request body, `500` Git failure on the producer.

Example `POST /api/v1/changes` response:

```json
{
  "change_id": "7dffde27-3af4-4df4-bf5b-713cd130bf48",
  "repository": {"name": "my-app", "branch": "main", "head": "9c1e…"},
  "created_at": "2026-11-12T10:00:00Z",
  "files": [
    {"path": "src/api/new_route.py", "operation": "renamed", "old_path": "src/api/old_route.py",
     "mode": "100644", "size": 15, "sha256": "…", "oid": "…", "base_oid": "…",
     "content": "Uk9VVEUgPSAnL25ldycK", "encoding": "base64"},
    {"path": "src/legacy/old_service.py", "operation": "deleted", "base_oid": "…",
     "old_path": null, "mode": null, "size": null, "sha256": null, "oid": null,
     "content": null, "encoding": null}
  ],
  "skipped": [{"path": "vendor/lib", "reason": "submodules are not supported"}],
  "total_size": 15
}
```

---

## Authentication and network configuration

* **Token.** A shared secret of at least 16 characters, compared in constant time.
  Generate one with `git-sync init`. If the producer starts without a token, it generates a
  one-time token and prints it. Prefer `GIT_SYNC_TOKEN` or the config file over `--token`,
  because command-line arguments are visible in process listings.
* **Bind address.** The producer listens on `127.0.0.1` by default. To accept connections
  from your machine, set `--host 0.0.0.0` (or a specific interface address). A warning is
  printed whenever the producer is reachable from the network.
* **Firewall.** Open the TCP port (default `8765`) on the test machine only to your workstation's IP.
* **HTTPS.** Start the producer with `--tls-cert cert.pem --tls-key key.pem`. For a self-signed certificate, give the
  consumer `--ca-cert cert.pem` (or set `consumer.ca_cert`). `--insecure` disables verification and should be avoided.

  ```bash
  openssl req -x509 -newkey rsa:2048 -nodes -days 365 -subj "/CN=192.168.1.100" \
     -addext "subjectAltName=IP:192.168.1.100" -keyout key.pem -out cert.pem
  git-sync producer --host 0.0.0.0 --tls-cert cert.pem --tls-key key.pem
  git-sync consumer --producer https://192.168.1.100:8765 --ca-cert cert.pem
  ```
* **SSH tunnel alternative.** If you are allowed to open an SSH session but not to copy files, keep the producer on
  localhost and run `ssh -L 8765:127.0.0.1:8765 user@test-machine`, then use `--producer http://127.0.0.1:8765`.

---

## Windows and Linux compatibility

Both modes run on Windows and Linux, and you can mix them (for example a Linux producer and a Windows consumer).

* Paths are always transmitted as `/`-separated paths relative to the Git root. The local root is resolved with `git rev-parse --show-toplevel`.
* **Line endings.** Conflict detection compares Git blob ids *after* Git's clean filters,
  so a CRLF checkout on Windows (`core.autocrlf=true`) is not seen as a conflict with an
  LF file on Linux. Received files are written byte-for-byte as they exist on the producer
  (usually LF). Git normalises them again when you `git add`.
* **Executable bit.** It is transmitted (`100755`) and applied on POSIX. On Windows the consumer keeps Git's tracked mode.
* **Symbolic links.** They are created when the OS allows it. Otherwise (Windows without
  Developer Mode) the link text is written as a regular file, which is what Git does with
  `core.symlinks=false`, and a warning is shown.
* **Windows file names.** Paths that Windows cannot represent (e.g. `aux.txt`, `a:b`, a trailing dot) are rejected before anything is written.
* **Case-only renames.** Renames such as `Foo.py` → `foo.py` work on case-insensitive file systems.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| `cannot reach producer at …: ConnectError` | Check that the producer is running, that it uses `--host 0.0.0.0` (not the default `127.0.0.1`), that the port is open in the firewall, and that the URL/port are correct. Try `curl http://HOST:8765/health`. |
| `producer rejected the token (HTTP 401)` | Both sides must use the same token. Run `git-sync config show` on each machine and check `GIT_SYNC_TOKEN`. |
| `producer URL is not configured` | Run `git-sync consumer --producer URL` once, or pass `--producer`, or set `GIT_SYNC_PRODUCER_URL`. |
| Exit code 3 / `CONFLICT` lines | Your local copy has edits to the same files. Commit or stash them (`git stash`), then pull again. Alternatively use `--skip-conflicts`, or `--force` (backups are kept). |
| `local HEAD differs from producer HEAD` warning | The two clones are at different commits. This is allowed: conflicts are evaluated per file content, but bring both clones to the same commit when you can. |
| `producer: working tree kept changing …` (409) | Something on the test machine is writing files continuously (a build, logs inside the repo). Wait for it to finish, or add the generated files to `.gitignore`. |
| A file is listed under "Not transferred by the producer" | It is a submodule, too big (`max_file_bytes`), or a symlink leaving the repository. Copy it another way or raise the limit. |
| `change set exceeds the configured limit` (413) | Raise `producer.max_total_bytes`, or commit/ignore large generated files on the producer. |
| `… is not inside a Git working tree` | `--project` must point inside a Git repository on both machines. |
| HTTPS certificate errors | Pass `--ca-cert` with the producer's certificate. Make sure the certificate's SAN matches the host/IP in the URL. |
| Need to undo an applied pull | Run `git checkout -- <file>` / `git clean` for added files, or copy files back from the backup directory printed at the end of the pull (`<repo>/.git/git-sync/backups/…`, see `manifest.json`). |

---

## Security considerations

* **The producer is read-only.** It runs only inspection commands (`status`, `ls-tree`,
  `hash-object`, `rev-parse`). It never writes, stages, or commits, and needs no remote
  configuration or credentials.
* **Restricted file access.** Only paths reported by Git inside the configured repository
  are read. Files are opened with `O_NOFOLLOW` where available, parent directories must
  resolve inside the repository, and symlinks are sent as links (never followed). Links
  pointing outside the repository are skipped. The API never accepts file paths from clients.
* **Authentication and limits.** All data endpoints require the bearer token. Request bodies are limited (`max_request_bytes`), and so are change-set sizes.
* **Untrusted input on the consumer.** Every path is validated, symlinked directories are
  never traversed, `.git` cannot be written (which blocks hook injection), checksums are
  verified before writing, and nothing received is ever executed. File modes are limited
  to `644`/`755`/symlink.
* **Plain HTTP is not secure, even on a private network.** Anyone on the path can read
  your source code and the token. Use HTTPS (`--tls-cert/--tls-key`), an SSH tunnel, or
  a network you fully trust. Stop the producer when you are not using it, and rotate the
  token (`git-sync init --force`) if it may have leaked.

---

## Development and tests

```bash
pip install -e ".[dev]"
pytest                    # unit + integration + e2e
pytest tests/unit         # fast unit tests only
```

Project layout:

```
src/git_sync/
├── cli/            main.py (root app, init, config), producer.py, consumer.py (consumer/pull/status), common.py
├── producer/       git_inspector.py (porcelain parsing), snapshot.py (consistent snapshot), service.py (cache), server.py (FastAPI)
├── consumer/       client.py (HTTPX), conflict_detector.py, file_applier.py (transactional), service.py (use cases)
├── domain/         models.py (Pydantic API models), enums.py, exceptions.py
├── security/       authentication.py (bearer token), path_validator.py
├── config/         settings.py (layered configuration)
└── gitcmd.py       shared, safe Git CLI wrapper
tests/
├── unit/           porcelain parsing, path validation, models/checksums, settings precedence
├── integration/    snapshots on temporary repos, REST API, producer→consumer sync, attacks, rollback
└── e2e/            real uvicorn server + Typer CLI
```

The integration tests use temporary Git repositories. Symlink tests are skipped
automatically where the OS doesn't allow creating symlinks (Windows without Developer Mode).

---

## Known limitations

* Change sets are JSON with base64 content, held in memory on both sides. That's fine for
  source code and assets up to hundreds of MiB, but not designed for multi-GiB files.
* Submodules, nested repositories, and Git LFS pointers are not expanded (LFS files are sent as their pointer text).
* Untracked rename detection pairs a deleted and an untracked file only when their content is identical.
* Merge-conflict states (`UU`, `AA`, …) are transferred as the current working-tree content, conflict markers included.
* Conflict detection is per file. Partial (hunk-level) merging is intentionally out of scope: commit or stash local edits first.
* File timestamps and permissions other than the executable bit are not preserved.

---

# Roadmap

| Version | Content |
|---|---|
| **1.0** | Git File Synchronizer (`git-sync`): producer/consumer CLI, REST API, conflict detection, transactional apply. |
| **Next** | Additional remote-development features will be added in upcoming versions, reusing the same security model and CLI conventions. |

Ideas and feature requests are welcome through GitHub issues.

---

# Contributing

1. Fork the repository and create a feature branch.
2. Install the development dependencies: `pip install -e ".[dev]"`.
3. Add tests for your change and make sure `pytest` passes.
4. Open a pull request describing the change and its motivation.

---

# License

Released under the MIT License.
