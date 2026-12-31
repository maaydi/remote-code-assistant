# Remote Code Assistant

![python](https://img.shields.io/badge/python-%E2%89%A53.11-blue)
![license](https://img.shields.io/badge/license-MIT-green)
![platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey)

- [What it is](#what-it-is)
- [Quick start](#quick-start-5-minutes)
- [Daily workflow](#daily-workflow)
- [Command reference](#command-reference)
- [Configuration](#configuration)
- [Agent setup](#agent-setup)
- [Security model](#security-model)
- [Troubleshooting](#troubleshooting)
- [Upgrading to v5](#upgrading-to-v5)
- [Upgrading to v4](#upgrading-to-v4)
- [Roadmap and known limitations](#roadmap-and-known-limitations)
- [Development](#development)

## What it is

**Remote Code Assistant (RCA)** lets you drive a coding agent (GitHub Copilot CLI or Claude Code CLI) that is
installed on a **remote machine** from the terminal of a **local machine** that has no agent installed, and bring
the agent's changes back into your **local Git clone** for review and commit.

This guide covers **RCA v6**. The HTTP API is still **v1**.

```text
  LOCAL machine (rca client)                         REMOTE machine (rca server)
  ┌───────────────────────────┐   HTTP + bearer     ┌─────────────────────────────┐
  │ REPL / scripts            │ ──────────────────▶ │ FastAPI                     │
  │ /run  /status  /pull ...  │ ◀────────────────── │ ├─ job manager ─▶ agent CLI │
  │ local Git clone           │   logs, snapshots   │ ├─ Git inspector/snapshots  │
  └───────────────────────────┘                     │ └─ server Git repository    │
                                                    └─────────────────────────────┘
```

Words used throughout: **remote** is the server machine and its repository; **local** is the client machine
and its clone. A **job** is one agent run. A **snapshot** is a consistent, checksummed capture of the remote
changes. A **pull** copies remote changes into your local working tree. A **checkpoint** is a Git commit made
in the *server* repository, never pushed.

These guarantees always hold (they are covered by tests):

1. The server never needs Git remote access and never pushes.
2. Nothing is committed automatically, on either side.
3. Remote changes affect your working tree only when you explicitly run `/pull` or `/import-commits`.
4. The client never sends filesystem paths; the server resolves everything.
5. `/pull` is checksum-verified, conflict-aware and transactional. `/import-commits` uses Git's cherry-pick recovery.
6. The server never writes outside its project directory.
7. There is no generic shell or command endpoint on the server.

Not included, on purpose: continuous background sync, auto-commit, auto-push, a database, a web UI,
multi-tenant hosting.

## Quick start (5 minutes)

### Prerequisites

Both machines need Python 3.11 or newer and `git` on `PATH`. The remote machine additionally needs a coding
agent to use `/run`; `/status` and `/pull` work without one.

- GitHub Copilot CLI: see GitHub's
  [installation](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/install-copilot-cli) and
  [authentication](https://docs.github.com/en/copilot/how-tos/copilot-cli/set-up-copilot-cli/authenticate-copilot-cli)
  guides. A GitHub Copilot subscription is required.
- Claude Code CLI (optional): `@anthropic-ai/claude-code` (`claude`), using `ANTHROPIC_API_KEY`,
  `CLAUDE_CODE_OAUTH_TOKEN`, or `claude auth login` in host mode.
- Docker with Linux containers, if you choose the (default) Docker runtime. See [Agent setup](#agent-setup).

### 1. Install (both machines)

```bash
pip install .
rca --version
```

For the comfortable terminal (history, tab completion, multi-line prompts, a status bar) on the **local** machine,
install the optional extra instead: `pip install ".[tui]"`. Without it the session uses a plain prompt.

`python -m remote_code_assistant` works too. For an offline machine, build wheels on a connected machine with
`pip wheel . -w dist`, copy them over, then `pip install --no-index --find-links dist remote-code-assistant`.

### 2. Remote machine: create the configuration and start the server

The server serves every Git repository directly inside one folder, its **projects root**. Each repository is a
project named after its folder. See [Projects](#projects).

Linux / macOS:

```bash
rca init --projects-root /opt/projects       # prints a generated token
export RCA_TOKEN='<token printed above>'
rca server --host 0.0.0.0 --port 8765
```

Windows (PowerShell):

```powershell
rca init --projects-root C:\dev\projects
$env:RCA_TOKEN = '<token printed above>'
rca server --host 0.0.0.0 --port 8765
```

The server binds to `127.0.0.1` unless you pass `--host`. To let it run agents, see [Agent setup](#agent-setup).
Plain HTTP is for trusted networks only: use [HTTPS or an SSH tunnel](#security-model) otherwise.

### 3. Local machine: connect from inside one of your clones

Linux / macOS:

```bash
cd ~/dev/my-app
export RCA_TOKEN='<the same token>'
rca init --server-url http://192.168.1.100:8765
```

Windows (PowerShell):

```powershell
Set-Location C:\dev\my-app
$env:RCA_TOKEN = '<the same token>'
rca init --server-url http://192.168.1.100:8765
```

`rca init` on the client contacts the server, lists its projects and saves the connection together with your
**projects root**: the folder that holds your clones. By default that is the parent of the clone you are in;
`--projects-root PATH` chooses another one. Project `NAME` on the server is `<projects_root>/NAME` on your
machine, so give each clone the same folder name as on the server. `rca init` does not clone anything. If it
cannot authenticate, no configuration is written.

### 4. Check, then work

```bash
rca doctor        # every line should be "ok"; a failing line says how to fix it
rca               # opens the interactive session
```

If `RCA_SERVER_URL` and `RCA_TOKEN` are already set in your environment, `rca init` needs no options.

## Daily workflow

The loop is: **run** an agent on the remote machine → **review** what changed → **pull** it into your clone →
commit **locally** with Git.

```text
my-app > /run "Implement the next task from the plan, run the tests and fix failures"
[remote] job 7a48bc282522400a81813eec2a3890f3  agent=copilot  timeout=1800s
... the agent's output streams here ...
[remote] completed · 2 modified, 1 added, 0 deleted · snapshot 9c1e0a2b
Next: /pull

my-app > /status
[remote] 3 pending change(s) on 'my-app', branch main (1.2 KiB)
  Unstaged:
  M  app.py        in sync
  M  tests.py      missing locally
  Untracked:
  A  service.py    missing locally
[local] 1 of 3 present. Run /pull to bring the rest.

my-app > /pull --dry-run
... the list of changes ...
[local] would apply 2 change(s), 0 conflicts. Nothing written.

my-app > /diff tests.py
[local] 1 file(s) would change under 'tests.py': your LOCAL tree -> the REMOTE one

M  tests.py
--- a/tests.py (local)
+++ b/tests.py (remote)
@@ -1,2 +1,3 @@
 def test_ok():
-    assert add(1, 1) == 3
+    assert add(1, 1) == 2
[local] nothing was written. Run /pull to apply.

my-app > /pull --job 7a48 --to-branch rca/7a48
... the list of changes ...
Create the LOCAL branch rca/7a48 and apply 2 change(s) to your working tree? [y/N]: y
[local] applied 2 change(s). Review with git diff, then commit locally with git.
Changed your mind before committing? `/undo` restores the files as they were before this pull.
my-app > /commit -m "Review job 7a48"
[local] committed b6130a2 on rca/7a48 (2 file(s)). Nothing was pushed.

my-app > /checkpoint -m "Add service"      # optional: commit on the server instead
Commit 3 file(s) in the REMOTE server repository? [y/N]: y
[remote] committed a83fb35 on main (3 file(s)). Nothing was pushed.

my-app > /exit
```

The transcript is illustrative: sizes and ids are made up. The prompt shows the server's project name. Output and
prompts always say which side they affect:
`[remote]` lines describe the server, `[local]` lines your clone. Colors are off when `NO_COLOR` is set or
when output is not a terminal.

Ctrl+C stops *displaying* a job and returns to the prompt; it does **not** cancel the remote job. Reconnect
with `/logs <id> --follow`, or stop it with `/cancel <id>`. A job id may be shortened to any unique prefix of at
least four characters (`/jobs` prints the first twelve).

### Reviewing before you pull: `/diff`

`/diff [path]` shows, as a unified diff, exactly what `/pull` would change in **your local files** (your file on
the `-` side, the remote one on the `+` side). Files you already have are left out, conflicting files are marked,
binary files are reported rather than printed, and nothing is written. `path` limits it to one file or a
directory. `/diff --remote` shows instead what the agent changed on the server compared with its last commit
(the server computes it from the snapshot; the path you give is only a filter on the snapshot's own file names).
Differences in line endings alone are not shown.

### Taking a pull back: `/undo`

Every pull keeps the files it replaced under `.git/rca/backups`. `/undo` puts your working tree back as it was
before the **last** pull: replaced files return, files the pull created are removed. It runs through the same
transactional applier as `/pull` (all or nothing), never touches your index or HEAD and never contacts the server.

- A file you changed **after** the pull is not overwritten: `/undo` stops with exit code `4` and lists them.
  `/undo --force` overwrites them after saving their current content in a new backup.
- `/undo --dry-run` lists what would be restored; `--yes` skips the confirmation.
- Running `/undo` again goes one pull further back, while those pulls are still among the ten kept backups.
- Pulls made by a release before 3.1 did not record what they left behind and cannot be undone this way; their
  backups remain on disk.

### Pulling and committing one job

`/pull --job <id>` uses the completed job's snapshot rather than the server's current working tree, so later
remote edits are not silently included. Use a short unique job-id prefix as printed by `/run` or `/jobs`.
`/pull --to-branch rca/<job>` creates and switches to a new local branch before applying the changes; if applying
fails, the branch is removed and the working tree is rolled back. Then review with `git diff` and run
`/commit -m "message"` to commit exactly the paths from that pull in your local clone. Git hooks run normally;
nothing is pushed and the server is not contacted. The standalone `rca commit` command works without a configured
or reachable server. `/checkpoint` remains the separate, optional command for committing on the server.

`/pull --as-patch changes.patch` writes a `git apply`-able patch instead of applying changes to your tree.
The target must be a new file in an existing folder. Binary and non-UTF-8 files are omitted with a warning; if
there is nothing patchable, no file is created. The patch can therefore be partial when such files are present.

Job-scoped changes are retained by the server for its five most recent completed jobs. If a changed file already
had uncommitted changes when its job started, that file is listed as skipped: the server cannot isolate only the
agent's edits within a whole-file snapshot. Use `/pull` to review all current remote changes instead. If the
server could not capture a job's starting state, `/pull --job` is refused rather than including unrelated edits.

### Importing commits already made on the server

Commit import requires RCA 4.0.2 or later on both the client and the server.

Run `/import-commits 3` (or `rca import-commits 3`) to cherry-pick the last three commits from the server's
current `HEAD` onto your current local branch, oldest first. Git preserves their messages, authors and author
dates, typically giving the local commits new IDs. The server is not changed, nothing is pushed, and `/pull`
still handles only uncommitted server changes.

Start on a local branch with a clean working tree and index. Select 1–100 commits with no merge commits in
the range. The server repository must not be a shallow clone, and the bundle is limited to 32 MiB. Your clone
must have the original parent of the oldest selected commit, if it has one. If the parent is missing,
request a larger linear range that reaches shared history. RCA retains the imported source history locally
so later imports can build on it even though your branch diverges. Use `--yes` to skip the confirmation,
not the safety checks.

If Git stops on a conflict, resolve and stage it in your clone and run `git cherry-pick --continue`, or run
`git cherry-pick --abort` to undo the in-progress import. If a commit is already applied and Git stops on an
empty change, use `git cherry-pick --skip` or abort. `/undo` only applies to `/pull`, not commit imports.

### The comfortable terminal

With the `[tui]` extra installed, an interactive session gets:

| Feature | How |
|---|---|
| History | Up/Down, Ctrl+R search, and grey suggestions from earlier lines. Kept in `history` next to your configuration file (user-only permissions where the OS supports it). Set `RCA_NO_HISTORY=1` to keep nothing. |
| Completion | Tab completes commands, `--options`, job ids (from the server) and the project name. Hidden commands are not offered. |
| Multi-line prompts | Enter submits, unless a quote is still open or the line ends in `\`: then it adds a line. `Esc` then `Enter` (or Ctrl+J) adds a line anywhere. A `\` at the end of a line joins it to the next like a shell does; a newline inside quotes stays part of the prompt. Ctrl+C drops the entry. |
| Status bar | Project · server URL · the running job (or "no job running"), refreshed every few seconds. For a project with agent execution disabled, it shows "agent execution disabled" and checks server health instead of polling jobs. It turns red when the server stops answering. |
| Tables | `/jobs` prints a table. |

Prompts are written in quotes, so a long task is: `/run "Implement the plan` ⏎ `Then run the tests"` ⏎. Piped
input, `--plain` (or `RCA_PLAIN=1`) and terminals that cannot be driven keep the plain `input()` prompt; the
commands behave identically either way.

### Live output

`/run` and `/logs --follow` receive the job's output as a live stream (Server-Sent Events from
`GET /api/v1/jobs/{id}/stream`). If the connection drops, the client reconnects and resumes from the last offset
it received, so nothing is shown twice or lost. A server without the stream endpoint, or a proxy that breaks
it, is handled by falling back to polling automatically; `--poll` forces polling.

How much there is to stream depends on the agent. Copilot prints its progress while it works. Claude Code runs in
its plain-text print mode, which prints only the final answer when it finishes, so a `claude` job shows little
more than the agent version until then, and a job that is cancelled or times out may have no agent output at all.

### Committing: `/checkpoint` versus `git commit`

`/commit -m "message"` commits exactly the paths written by the last `/pull` in **your local clone**. It does
not contact the server or push. Git hooks run normally; if a hook rejects the commit, nothing is committed and
the pull remains available to retry.

`/checkpoint -m "message"` creates a checkpoint on the remote server's current branch and never pushes. The
`/commit` command is local only; the remote API is `/api/v1/checkpoint` (there is no
`/api/v1/commit` endpoint).

To make sure you checkpoint exactly what you reviewed:

- The client takes a fresh remote snapshot and refuses to continue unless every remote change is already in
  your local project (run `/pull` first).
- The server re-checks that its HEAD and changed files still match that snapshot, and rejects the checkpoint
  if anything changed in between.
- Checkpoints are rejected while a job is running, and no job can start while a checkpoint is in progress.
- Only the verified paths are committed (`git commit --only`).

The server's Git identity is used by default; if none is configured, pass `--author "Name <email>"`.
Repository hooks run normally; if a hook rejects the commit, the verified paths stay staged on the server and
nothing is committed. Hooks such as a slow `pre-commit` can outlast the client's request timeout (`timeout` in
the client configuration, default 120 s); pass `--no-verify` to skip the server's hooks for that checkpoint.
Undo on the server with Git (for example `git reset --soft HEAD~1`).

### The same thing in scripts

Every slash command has an identical `rca` subcommand with the same flags and the same exit codes. Put
connection options **before** the subcommand:

```bash
rca --server http://192.168.1.100:8765 status
rca run "Implement the next task" --dry-run
rca jobs
rca logs 7a48 --follow
rca diff
rca pull --job 7a48 --to-branch rca/7a48
rca commit -m "Review job 7a48" --yes      # local only; no server options required
rca pull --as-patch changes.patch
rca import-commits 3 --yes
rca undo --dry-run
rca checkpoint -m "Implement the next task" --yes
```

For repeatable prompts, add a `[prompts]` table to the client configuration:

```toml
[prompts]
implement = "Implement task {task}, run its tests, and fix failures."
```

Then invoke `/run @implement task=T001` in the session or `rca run @implement task=T001`. Template placeholders
must be supplied once each as `key=value`; quote values containing spaces. `/prompts` lists the configured names
and required values. Templates are local configuration and are sent to the server only when invoked.

Exit codes: `0` ok · `1` command failed · `2` usage or configuration error · `3` server unreachable or token
rejected · `4` pull or commit import blocked by conflicts · `5` job failed · `6` job timed out · `7` job cancelled ·
`130` interrupted.

When commands are piped into the session, it stops at the first failure and returns that command's exit code.
Interactive sessions report the error and keep the prompt open.

## Command reference

The same names work in the session (`/pull`) and on the command line (`rca pull`). Type `/help` for the list
and `/help <command>` for details.

| Command | Side | What it does |
|---|---|---|
| `/help [command] [--all]` | — | Commands grouped as Session / Inspect / Run / Sync / Remote Git. `--all` also lists hidden commands. |
| `/info` | — | Connection (URL, TLS state), client/server/API versions, server start time, project and its clone, projects root, agent readiness, limits. |
| `/doctor [--json]` | both | Ordered health checks with a fix for each problem. See [Troubleshooting](#troubleshooting). |
| `/ls` | remote (read) | List the server's projects (names only, never server paths), each with its clone on this machine (`<projects_root>/NAME`) or `(no local clone yet: …)`. `*` marks the project in use. |
| `/use [NAME \| -]` | session | Switch the session to the server's project NAME; later commands run on it. An unknown name fails with `no project with name "NAME" on the server`. `-` goes back to the previous project; no argument shows the current one. A missing clone is only a warning: `/run`, `/jobs` and `/logs` work without it, while `/pull`, `/diff`, `/status` and the other local commands need it. |
| `/status [--no-untracked]` | remote + local (read) | Remote changes grouped by Git state and operation, with local presence (`in sync`, `missing locally` or `differs locally`). |
| `/run "task"` or `/run @template key=value` or `/run --prompt "task" [--agent NAME] [--timeout S] [--model M] [--allow-all] [--fusion-tier TIER] [--dry-run] [--idempotency-key K] [--poll]` | remote | Start an agent job and stream its output. `--agent` defaults to the server's default agent. Templates are read from client `[prompts]` configuration. |
| `/prompts` | local (read) | List local prompt templates and the values each requires. |
| `/jobs [id]` | remote (read) | Without an id: list jobs (id, status, age, agent, changed files). With an id: details (exit code, timings, snapshot, error). |
| `/logs <id> [--follow [--poll]]` | remote (read) | Replay a job's output from the start; `--follow` keeps streaming until it ends (`--poll`: polling instead of the live stream). Safe to repeat after a disconnect. |
| `/cancel <id>` | remote | Ask the server to stop a running job. |
| `/diff [path] [--remote] [--no-untracked]` | local (read) | Unified diff of what `/pull` would change in your local files; `--remote` shows what the agent changed on the server since its last commit. Writes nothing. |
| `/pull [--job ID] [--to-branch NAME] [--as-patch FILE] [--dry-run] [--force \| --skip-conflicts] [--yes \| -y] [--no-untracked]` | **local** (write) | Preview, confirm and apply remote changes transactionally. `--job` scopes to a retained job snapshot; `--to-branch` creates a local review branch; `--as-patch` writes a patch without applying it. |
| `/import-commits N [--yes \| -y]` | **local** (write) | Cherry-pick the last N server commits onto your current local branch, oldest first, preserving messages and authors. |
| `/undo [--dry-run] [--force] [--yes \| -y]` | **local** (write) | Restore your working tree to its state before the last `/pull`, from the backups it kept. Leaves files you changed since unless `--force`. No server contact. |
| `/commit -m "msg" [--author "Name <email>"] [--yes \| -y]` | **local** (write) | Commit exactly the paths of the last pull in your clone. Hooks run; no server contact and nothing is pushed. |
| `/checkpoint -m "msg" [--author "Name <email>"] [--no-verify] [--yes \| -y]` | **remote** (write) | Commit already-pulled changes in the server repository (`--no-verify` skips its hooks). Never pushes. |
| `/exit` (`/quit`) | — | Close the session. |

To run Claude Code instead of Copilot (with `--allow-all` bypassing tool permission prompts):

```text
/run "Implement the next task and run the tests" --agent claude --model sonnet --allow-all
```

To use Copilot Fusion with high effort and all tool, path and URL permissions:

```text
/run "Implement the next task and run the tests" --agent copilot --model fusion --fusion-tier high --allow-all
```

Or from PowerShell:

```powershell
rca run "Implement the next task and run the tests" --agent copilot --model fusion --fusion-tier high --allow-all
```

`--fusion-tier` accepts `standard`, `high` or `max` and requires `--model fusion` (Copilot only; rejected by
`claude`). Without it, Copilot chooses its default tier. `--allow-all` replaces the server's configured tool
allowlist for that job (`--allow-all` on Copilot, `--dangerously-skip-permissions` on Claude); use it only for
trusted tasks. Docker/OS restrictions still apply, but host mode has no isolation. Without `--allow-all`, each
provider's configured allowlist is unchanged. Both client and server must support these options, and the server's
agent CLI must support the requested flags; otherwise the job fails explicitly. `--dry-run` checks flag support
without starting the agent.

Option rules are the same everywhere: unknown, repeated or valueless options are rejected. A task that begins with
a dash is written `/run --prompt "-fix the bug"` (in the session, `/run -- "-fix the bug"` also works). `/pull --dry-run` never writes anything; `--yes` skips the confirmation but **not** the
conflict checks; `--force` overwrites conflicting files after backing them up; `--skip-conflicts` applies only
the non-conflicting changes.

Status groups overlap: a file may appear under both staged and unstaged, and a rename or deletion also appears
in its Git-state group. The summary counts each file once. Against an older server without grouped status, the
client displays the original ungrouped list.

`rca config` prints the effective configuration with the token masked (`--show-token` reveals it). The session itself
also accepts `rca --plain` (or `RCA_PLAIN=1`) to use the plain prompt.

The legacy command names and configuration inputs were removed in 4.0; see [Upgrading to v4](#upgrading-to-v4).

### How a pull works

1. The server inspects Git status and builds a snapshot of modified, added, deleted, renamed and (optionally)
   untracked files.
2. The client validates paths, checksums, file modes and symlink targets.
3. It compares your local content with the snapshot's base content to detect conflicts.
4. `/pull` previews the changes and asks for confirmation.
5. Application is transactional: replaced files and transaction manifests are kept under `.git/rca/backups`, and everything is
   rolled back if a step fails. The newest ten transactions are kept; `/undo` uses them to reverse the last pull.

Different local and remote HEAD commits produce a warning; conflicts are still evaluated per file. Nothing is
synchronized in the background.

## Configuration

`rca init` writes the user configuration to `%APPDATA%\remote-code-assistant\config.toml` on Windows, or
`$XDG_CONFIG_HOME/remote-code-assistant/config.toml` (default `~/.config/remote-code-assistant/config.toml`)
elsewhere. `rca init --local` writes `remote-code-assistant.toml` in the current directory, `--path` chooses
another file and `--force` permits replacing one. `rca config` shows the result.

Server file (remote machine):

```toml
[server]
projects_root = "/opt/projects"     # every Git repository directly inside is a project
# exclude = ["archive-*"]           # folder-name globs that are never served
host = "127.0.0.1"
port = 8765
# tls_cert, tls_key, max_request_bytes, max_file_bytes, max_total_bytes

[security]
# Prefer RCA_TOKEN over storing the token here.

[execution]
default_agent = "copilot"           # or "claude"
enabled_agents = "copilot,claude"   # comma-separated list (or set enabled = true on [agents.<name>])

[agents.copilot]
# enabled = false                   # turns it off even when listed in enabled_agents
runtime = "docker"                  # or "host" (no isolation)
executable = "copilot"
image = "rca-copilot:latest"
timeout = 1800
max_timeout = 3600
allowed_tools = "write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)"
# max_output_bytes, max_workspace_bytes, max_file_bytes, max_jobs

[agents.claude]
# enabled = false                   # turns it off even when listed in enabled_agents
runtime = "docker"                  # or "host" (no isolation)
executable = "claude"
image = "rca-claude:latest"
timeout = 1800
max_timeout = 3600
allowed_tools = "Read,Edit,Write,Glob,Grep,Bash(git *),Bash(python *),Bash(pytest *),Bash(npm *)"
```

Client file (local machine):

```toml
[client]
server_url = "http://192.168.1.100:8765"
projects_root = "C:\\dev\\projects"  # your clones: project NAME is <projects_root>/NAME
                                    # (default: the parent of the clone you are in)
timeout = 120.0
verify_tls = true
# ca_cert

[prompts]
implement = "Implement task {task}, run its tests, and fix failures."
```

### Projects

The server is the source of truth for which projects exist. Every Git repository **directly** inside
`[server].projects_root` is a project, named after its folder:

```text
/opt/projects/              <- [server].projects_root
├── my-api/   (Git)         -> project "my-api"
├── my-web/   (Git)         -> project "my-web"
├── notes/    (no .git)     -> not a project
└── archive-2020/ (Git)     -> not served with exclude = ["archive-*"]
```

- Projects are found **while the server runs**: clone a repository into the folder and it is served within
  seconds, with no restart. Remove one and requests for it fail at once; a job still running in it finishes first.
- Not served: hidden folders, folders matching `[server].exclude` (globs, any letter case), folders whose name
  is not a valid project name (1–64 letters, digits, `.`, `_`, `-`), names that differ only in letter case,
  nested repositories, and **symlinks or Windows junctions**, which are never followed, so nothing outside the
  folder is served.
- Each project runs **one job at a time** (its own lock), and `[execution] max_concurrent_jobs` (default 1) caps
  the total. A value above 1 needs every enabled `[agents.<name>]` entry to use Docker, because the host runtime is
  not isolated. A job that would exceed the limit is refused with 409.
- Every project route names its project (`project` query parameter or request body field). On `rca server` it is
  always required, even with one project, so adding a clone never changes what a request means.
  `GET /api/v1/projects` returns names only, and `GET /api/v1/projects/NAME` returns one project or
  404 `no project with name "NAME"`.
- Tokens can be limited to some projects (`rca token create ci --scopes read --projects my-api`). Such a token
  sees only those names, and the others answer like projects that do not exist (404). A token without
  `--projects`, and `RCA_TOKEN`, reach every project.

On the client, project `NAME` lives at `<projects_root>/NAME`; there is no per-project mapping:

```text
C:\dev\projects\            <- [client].projects_root
├── my-api\                 -> clone of project "my-api"
└── my-web\                 -> clone of project "my-web"
```

- A command run on its own (`rca status`, `rca pull`) works on the project whose folder you are in. Outside every
  project folder it fails with `no project selected` and tells you how to choose.
- A session (`rca`) starts on that project too, or with none (prompt `~ >`). `/ls` lists the server's projects and
  `/use NAME` switches to one; `/use -` goes back.
- RCA does not check that your clone shares history with the server's repository: what a `/pull` applies to it is
  your call. `/pull` still checks every file for conflicts and can be undone with `/undo`, and
  `/import-commits` brings server commits over to align the history.
- `/doctor` has *Project selected*, *Projects root* and *Local Git working tree* checks.

Rules:

- Precedence: command-line options > `RCA_*` environment > file > defaults. Variable names are
  `RCA_TOKEN`, `RCA_SERVER_URL`, and `RCA_<SECTION>_<KEY>` such as `RCA_SERVER_PORT` and `RCA_CLIENT_TIMEOUT`.
  Agent entries are configured in `[agents.<name>]` tables; the old `RCA_COPILOT_*`
  variables are not read.
- Discovery order for the file: `--config`, `RCA_CONFIG`, `remote-code-assistant.toml` in the current
  directory, then the user file.
- The token comes from `RCA_TOKEN` or `--token` at run time, or from a file written by `rca init` (readable by
  you only). It is masked in `rca config`, logs and job output. Prefer the environment variable on shared
  machines.
- Keep configuration, TLS, token and state files **outside** the projects root.
- `server.projects_root` is the folder of repositories on the remote machine and `client.projects_root` the
  folder of clones on yours. The two files normally live on different machines; one file can hold both sides.
  `server.exclude` is read from the file only.
- Legacy `[producer]` / `[consumer]` sections, `client.producer_url`, `GIT_SYNC_*`, `GIT_SYNC_CONFIG`,
  `git-sync.toml`, and `[copilot]` configuration are not read. Use `[server]`, `[client]`, `server_url`, and
  `[agents.<name>]` instead. `GIT_SYNC_*` is still stripped from agent child-process environments as a safety
  measure; it is not a configuration source.

## Agent setup

Execution is **disabled by default**. The server administrator enables it and chooses the runtime; clients cannot
choose or change it. Setup details, limits and the design note are in [docs/agents.md](docs/agents.md).
Short version:

**Docker runtime (default, recommended).** Build the image(s) once on the remote machine, enable the agent(s)
via `[agents.<name>]` or `[execution].enabled_agents`, and give the server the provider credential
(`COPILOT_GITHUB_TOKEN` for Copilot; `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN` for Claude):

```bash
docker build -t rca-copilot:latest docker/copilot
docker build -t rca-claude:latest docker/claude
export COPILOT_GITHUB_TOKEN='<copilot-token>'
export ANTHROPIC_API_KEY='<anthropic-api-key>'
rca server --config server.toml --host 0.0.0.0
```

```powershell
docker build -t rca-copilot:latest docker/copilot
docker build -t rca-claude:latest docker/claude
$env:COPILOT_GITHUB_TOKEN = '<copilot-token>'
$env:ANTHROPIC_API_KEY = '<anthropic-api-key>'
rca server --config server.toml --host 0.0.0.0
```

**Host runtime (no isolation).** Runs the installed CLI directly in the server repository with the server
account's login (`copilot login` or `claude auth login`). Configure the runtime in `[agents.<name>]`; the server
requires at least one enabled Docker agent alongside a host-runtime agent. See [docs/agents.md](docs/agents.md)
for this restriction and the risks before enabling it.

```bash
copilot login                        # or: claude auth login
rca server --config server.toml
```

```powershell
copilot login                        # or: claude auth login
rca server --config server.toml
```

Then, from the client, run `/doctor` (the *Agent* line must be `ok`) and try
`/run "Inspect the project" --dry-run` before running a real task.

## Security model

- **One shared bearer token**, compared in constant time. Whoever holds it can read every repository in the projects root and
  start agent jobs, so treat it as remote code execution on the server account.
- **Use HTTPS or an SSH tunnel outside a trusted network.** HTTPS: `rca server --tls-cert cert.pem --tls-key
  key.pem` and `rca --ca-cert ca.pem …` on the client (the certificate must match the host name). SSH tunnel:
  `ssh -L 8765:127.0.0.1:8765 user@remote-host`, then point the client at `http://127.0.0.1:8765`.
  `/doctor` warns about plain HTTP to a non-loopback host and about `--insecure`.
- **Tokens can be limited to projects** (`rca token create NAME --projects a,b`), on top of their scopes. A
  server never reveals a path, only names, never lists projects a token may not use, and answers requests for
  them like requests for projects that do not exist.
- **Anything cloned into the projects root is served.** Keep only repositories you mean to expose there, or hide
  some with `[server].exclude`. Links out of the folder are never followed.
- **Docker is not a hardened multi-tenant sandbox; host mode is not isolated at all**; agent tool allowlists
  are not a security boundary; secret redaction only catches literal token text.
- **Applying files with `/pull`** validates paths (no traversal, no writes into `.git`, no symlinked
  directories), checks checksums and conflicts, and never executes received code.
- **Import commits only from a trusted server**. `/import-commits` uses Git to validate the bundle and
  cherry-pick, not the `/pull` path validator. Your locally configured Git hooks and filters may run.

The full threat model and the controls behind these points are in [docs/security.md](docs/security.md);
to report a vulnerability see [SECURITY.md](SECURITY.md).

## Troubleshooting

Run `rca doctor` first: each failing check prints the fix below.

| Symptom (`/doctor` check) | Fix |
|---|---|
| *Server reachable* fails: cannot reach server | Is `rca server` running? Check the URL and port, the server's `--host` bind address and any firewall. Try `curl http://HOST:8765/health`. |
| *Server reachable* fails: address answers but is not a server of this version | Check the URL; make sure it is an RCA server. |
| *Server reachable* fails: no server URL is configured | `rca --server URL …`, set `RCA_SERVER_URL`, or run `rca init --server-url URL`. |
| *Token accepted* fails | Use the same `RCA_TOKEN` on both machines. A server started without a token prints a one-time token at startup. |
| *Transport security* warns | Serve over HTTPS (`--tls-cert`/`--tls-key`, client `--ca-cert` for a private CA) or use an SSH tunnel. |
| *Versions compatible* warns or fails | Upgrade the older side (update the checkout and run `pip install -U .`, or install the newer wheel). A different API or major version fails; a different minor version only warns. |
| *Project selected* warns, or `no project selected` | Run the command from inside `<projects_root>/NAME`, or start a session (`rca`) and switch with `/use NAME`. `rca ls` lists the server's projects. |
| `no project with name "X" on the server` | The server has no Git repository named `X` directly in its projects root, or this token may not use it (`--projects`). Check `rca ls`; a fresh clone on the server shows up within seconds. |
| *Projects root* fails | Set `[client].projects_root` (or `--projects-root`) to the folder that holds your clones. |
| `project 'X' has no local clone yet`, or *Local Git working tree* warns | Clone or copy the project to `<projects_root>/X`, with the same folder name as on the server. `/run`, `/jobs` and `/logs` work without it. |
| `no projects root configured` (`rca server`) | Set `[server].projects_root`, or pass `rca server --projects-root PATH`. |
| `… was removed in 5.0` | The configuration still uses a 4.x setting; the message names its replacement. See [Upgrading to v5](#upgrading-to-v5). |
| A job is refused with 409 although nothing runs in this project | `execution.max_concurrent_jobs` is used up by another project. Wait, cancel that job, or raise the limit (Docker runtime only). |
| *Local Git working tree* fails | `<projects_root>/X` exists but is not a Git working tree of its own: clone into it or run `git init` there. |
| *Local Git* fails | Install Git and put `git` on `PATH`. |
| *Agent* warns: disabled on the server | Add an enabled `[agents.<name>]` entry or `[execution].enabled_agents` on the server (see [Agent setup](#agent-setup)). `/status` and `/pull` work without it. |
| *Agent* fails: missing options | The agent CLI is too old. Docker: rebuild with `--build-arg COPILOT_VERSION` or `--build-arg CLAUDE_CODE_VERSION`. Host: update the executable. |
| *Agent* fails: `COPILOT_GITHUB_TOKEN` / `ANTHROPIC_API_KEY` | Set `COPILOT_GITHUB_TOKEN` (Copilot) or `ANTHROPIC_API_KEY` / `CLAUDE_CODE_OAUTH_TOKEN` (Claude) in the server's environment and restart the server. |
| *Agent* fails (host runtime) | Install the native CLI (`copilot` or `claude`), run `copilot login` or `claude auth login` as the account running the server, and set `executable` in `[agents.<name>]` if needed. |
| *Agent* fails (Docker runtime) | Start Docker (Linux containers) and build the image (`docker build -t rca-copilot:latest docker/copilot` or `docker build -t rca-claude:latest docker/claude`). Disabled agents do not fail `/doctor`. |
| *Old backups* note | Backups from a 2.x pull remain in `.git/git-sync/backups`; nothing reads them any more. Delete them when you no longer need them. |
| `/pull` reports conflicts (exit 4), nothing applied | Commit or stash local edits, or use `/pull --skip-conflicts` or `/pull --force` (backs up replaced files first). `/diff` shows what would be overwritten. |
| `/undo` reports files changed since the pull (exit 4) | Save or commit those files, or use `/undo --force` (their current content is backed up first). |
| `/undo` says there is nothing to undo | There is no earlier pull recorded in this clone (pulls made before 3.1 are not recorded), or it was already undone. |
| Job output arrives in bursts or not at all until the end | For `claude` jobs this is expected (see [Live output](#live-output)). Otherwise a proxy is buffering the live stream. Use `--poll` (for example `/run "…" --poll`); the client also falls back by itself when the stream fails. |
| The prompt has no history or completion | Install the extra (`pip install ".[tui]"`); it also needs a real terminal, not a pipe, and no `--plain`/`RCA_PLAIN`. |
| The prompt shows `...` after Enter | A quote is still open or the line ends in `\`. Finish it, or press Ctrl+C to drop the entry. |
| Server working tree kept changing | Wait for writers and builds to finish, or ignore generated files. |
| Snapshot exceeds limits | Raise `server.max_file_bytes` / `server.max_total_bytes`, or ignore large generated files. |
| HTTPS certificate errors | Give the client the server's CA certificate with `--ca-cert`; its subject alternative name must match the host. |
| `/pull --job` says the server cannot serve job changes | Upgrade the server to 3.2 or newer, or use `/pull` for all current remote changes. |
| `/pull --job` lists a file as skipped | That file already had changes when the job started; review it with `/pull` rather than mixing earlier and job edits. |
| `/pull --as-patch` warns about binary or non-UTF-8 files | Those files cannot be represented in the text patch and are omitted. The patch may be partial; pull them normally or handle them separately. |
| `/commit` says there is no pull on record | Run `/pull` first. The command commits only the latest pull recorded in this local clone. |
| Job history is gone | Job history and logs persist across restarts unless `persist = false` or the retention passed (see [docs/operations.md](docs/operations.md)). `/info` shows the start time. |
| A job is stuck after a forced server kill | A Docker job can leave a container running: `docker rm -f rca-<job-id>`. |
| Wrong `rca` runs, or an old entry point fails | Reinstall (`pip install -e .`) so the generated `rca` script matches the package. |

## Upgrading to v5

RCA 5.0 replaces per-project configuration with one projects root on each side. Upgrade the client and the
server together with `pip install -U .` (or install the newer wheel); `rca --version` then shows 5.0.0 on both.

| Removed input (4.x) | Use instead |
|---|---|
| `[server].project = "/srv/my-app"`, `rca server --project PATH` | `[server].projects_root = "/srv"`, `rca server --projects-root PATH`: every repository in it is served |
| `[projects.<name>] path`, `enabled = false` | Folders in `[server].projects_root`; `[server].exclude = ["glob"]` |
| `[client].project`, `[projects.<name>] local_path`, `rca --project PATH` | `[client].projects_root` (project NAME is `<projects_root>/NAME`); run commands from inside the clone |
| `[client].use`, `RCA_CLIENT_USE`, `rca --use NAME`, `rca use NAME` | Run commands from inside the project's clone, or `/use NAME` in a session |
| `/projects`, `rca projects` | `/ls`, `rca ls` |

- A file that still has a removed setting fails with a message naming its replacement.
- Moving from `project = "/srv/my-app"` to `projects_root = "/srv"` also serves the other repositories in `/srv`.
  Hide them with `exclude`, or give the server a folder of its own.
- Job history is kept: without `state_dir`, a project keeps the state folder it had as a 4.x single-project
  server. With `state_dir`, projects keep their history in `<state_dir>/projects/<name>`.
- On a 5.0 server, every project route needs `project`, and a project a token may not use answers 404 instead of
  403.

## Upgrading to v4

RCA v4 removes legacy commands and settings from 2.x and 3.x. Upgrade both the client and the server, and use the
current names and schema:

| Removed input | Use instead |
|---|---|
| `/fetch`, `rca fetch` | `/pull`, `rca pull` |
| `/copilot`, `rca copilot` | `/run --agent copilot`, `rca run --agent copilot` |
| `/job <id>`, `rca job` | `/logs <id> --follow`, `rca logs <id> --follow` |
| `/cd` or naming a remote project as a command argument | `/use NAME` in a session (see [Upgrading to v5](#upgrading-to-v5)) |
| Remote `POST /api/v1/commit` | `POST /api/v1/checkpoint` |
| `[producer]`, `[consumer]`, `client.producer_url`, `GIT_SYNC_*`, `GIT_SYNC_CONFIG`, `git-sync.toml` | `[server]`, `[client]`, `client.server_url`, supported `RCA_*` variables, `remote-code-assistant.toml` |
| `[copilot]`, `RCA_COPILOT_*` | `[agents.copilot]` in the server TOML file |

The removed CLI names and slash commands now fail instead of printing deprecation warnings. The local `/commit`
and `rca commit` remain the only commit command; remote commits use `/checkpoint` and the `/api/v1/checkpoint`
endpoint. `GIT_SYNC_*` values are not loaded, though the prefix remains stripped from agent child environments
as a defense-in-depth measure. Existing 2.x backup files under `.git/git-sync/backups` are not read; delete them
when they are no longer needed. Upgrade the client and server together, update the checkout, and reinstall with
`pip install -U .` (or install the newer wheel). See [CHANGELOG.md](CHANGELOG.md) for the full list.

## Roadmap and known limitations

**Known limitations**:

- **Copilot and Claude are the bundled providers.** Additional adapters can be registered via
  `register_agent_factory()` and `[agents.*]`. See [docs/agents.md](docs/agents.md#configuring-agents).
  Each project runs one job at a time across its agents; parallel jobs across projects require Docker.
- **A project is a folder directly inside the projects root.** Renaming the folder makes it a new project with a
  new job history. Nested repositories are not projects, and the clone must have the same folder name as on the
  server.
- **`/undo` reverses only pulls made by 3.1 or later**, and only the newest ten transactions are kept. It cannot
  restore a file whose backup you deleted.
- **One active job per project** (and at most `execution.max_concurrent_jobs` across projects). Jobs, logs and
  idempotency keys persist across restarts (see [docs/operations.md](docs/operations.md)).
- `/pull --job` cannot isolate edits within a file that already had pending changes when the job started; those
  paths are skipped and identified. The endpoint requires a server that can capture job-scoped snapshots (3.2+).
- `--as-patch` writes text patches only. Binary and non-UTF-8 files are explicitly omitted, so a patch can be partial.
- Submodules, nested repositories and Git LFS objects are not expanded; partial (hunk) merging, timestamps and
  permissions other than the executable bit are not transferred. Snapshots are held in memory and are not meant
  for multi-GiB transfers.

**Release milestones** (see the [changelog](CHANGELOG.md) for details):

| Release | Theme | Contents |
|---|---|---|
| 6.0.0 (current) | Built-in Claude Code | Built-in `claude` provider (`ClaudeAgent`), `docker/claude/Dockerfile` (`rca-claude:latest`), `ANTHROPIC_API_KEY`/`CLAUDE_CODE_OAUTH_TOKEN` & `claude auth login` support, `[execution].enabled_agents` & `[execution].default_agent`, enabled-only `/doctor` checks, `--agent` tab completion. |
| 5.0.0 | Projects root | One `projects_root` per side; projects found while the server runs; `/ls` and `/use NAME`; the project comes from the folder you are in; `GET /api/v1/projects/{name}`; `[server].exclude`. Per-project settings removed. |
| 4.0.2 | Commit import | [`/import-commits N`](#importing-commits-already-made-on-the-server) cherry-picks server commits locally without pushing. |
| 4.0.0 | Multi-agent and cleanup | `[agents.*]` configuration, registered provider adapters, and per-provider routing and capabilities. Copilot is the only bundled provider. Legacy aliases, settings and `/api/v1/commit` were removed; `/commit` is local only. |
| 3.4 | Multi-project | `[projects.<name>]` registry, `/use`, per-project locks, `max_concurrent_jobs`, client `local_path` mapping, project-limited tokens. |
| 3.3 | Operate it as a service | Persistent jobs and logs, audit log, scoped tokens (`read`/`run`/`checkpoint`), rate limiting, notifications, service units. |
| 3.2 | Review-friendly workflow | `/pull --job`, `--to-branch`, `--as-patch`; a local, offline `/commit`; prompt templates (`/run @implement task=T001`). |
| 3.1 | Comfortable terminal and review | `prompt_toolkit` session (history, completion, multi-line prompts, status toolbar) as the optional `[tui]` extra; `/diff` before pulling; SSE log streaming with polling fallback; `/undo` of the last pull. |

Explicitly rejected for now: web UI, database or message broker, continuous sync, server-side push,
auto-commit, remote shell, plugin marketplace.

## Development

```bash
pip install -e ".[dev]"      # includes the optional [tui] dependencies, so the prompt tests run
python -m pytest
ruff check src tests
mypy
```

- `src/remote_code_assistant/cli/`: Typer entry point, output helpers (side tags, colors, exit codes).
- `src/remote_code_assistant/client/`: HTTP client (including the SSE reader), session context, REPL (`shell.py`; the
  optional `tui.py` holds everything that needs `prompt_toolkit` and is imported lazily), `doctor.py`, `commands/`.
- `src/remote_code_assistant/server/`: FastAPI app, job manager, agents and runtimes, capabilities.
- `src/remote_code_assistant/sync/`, `git/`, `domain/`, `security/`: snapshots, conflict detection,
  transactional apply and undo, diffs, the Git wrapper, shared models and safety helpers.
- `src/remote_code_assistant/config/`: models, loader and per-agent configuration.
- `tests/`: unit, integration and real-server CLI tests using temporary Git repositories. No test starts a real
  agent, Docker or the network beyond loopback. Symlink tests skip when the OS does not permit symlinks.

The package version is defined once, in `pyproject.toml`, and read from the installed metadata.

### Extending commands

Subclass `Command` (`client/commands/base.py`), implement `command()`, `documentation()` and
`execute(context, arguments)`, then register an instance in `default_registry()`. Dispatch, `/help`, grouping and
aliases come from the registry; parse options with `commands.parser.parse`. Tab completion reads the `--options`
from `documentation()`; override `completes()` (`"job"`, `"project"` or `"command"`) to complete the first argument.
Override `is_enabled()` and
`on_disable()` to switch a command off with an explanation.

Contributions and feature requests are welcome.

## License

MIT. See [LICENSE](LICENSE).
