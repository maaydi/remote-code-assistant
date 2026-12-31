# Remote Code Assistant - Architecture & Development Guide

This guide provides AI coding agents with essential knowledge to navigate, understand, and extend the **Remote Code Assistant (RCA)** project efficiently.

## Project Overview

RCA enables running a coding agent (e.g., GitHub Copilot CLI) on a **remote machine** from a **local terminal**, then bringing the agent's changes back into your local Git clone for review.

### Core Architecture

```
┌───────────────────────────┐   HTTP + bearer   ┌─────────────────────────────┐
│ REPL / scripts            │ ───────────────▶  │ FastAPI                     │
│ /run  /status  /pull ...  │   logs, snapshots │ ├─ job manager ─▶ agent CLI │
│ local Git clone           │                    │ ├─ Git inspector/snapshots  │
└───────────────────────────┘                    │ └─ server Git repository    │
                                                  └─────────────────────────────┘
```

- **Remote**: Server machine with the agent and its repository (no Git push access)
- **Local**: Client machine with RCA client and Git clone
- **Job**: One agent run
- **Snapshot**: Consistent, checksummed capture of remote changes
- **Pull**: Copies remote changes into your local working tree

### Key Guarantees

1. Server never needs Git remote access; never pushes
2. Nothing committed automatically on either side
3. No remote changes applied to the working tree without explicit `/pull` or `/import-commits`
4. Client never sends filesystem paths
5. `/pull` is checksum-verified, conflict-aware, transactional, and reversible; `/import-commits` uses Git cherry-pick
6. Server never writes outside its project directory
7. No generic shell or command endpoint

## Build & Test Commands

```bash
# Use the existing project virtual environment for local lint and tests
ci/run-local.sh --local lint test

# Install dependencies
pip install -e ".[dev]"

# Lint
ruff check src tests

# Type check
mypy

# Run tests (with coverage)
pytest --cov --cov-report=term-missing

# Unit tests
pytest tests/unit/

# Integration tests
pytest tests/integration/

# End-to-end tests
pytest tests/e2e/

# Build package
python -m build

# Install in development mode
pip install -e .

# Run RCA server (requires an enabled agent in server.toml)
rca server --config server.toml
```

The Docker matrix entry point remains `ci/run-local.sh lint test`; it tests the copied working tree on Python 3.11–3.13.

## Project Structure

### Core Modules

| Directory | Purpose | Key Files |
|-----------|---------|-----------|
| `src/remote_code_assistant/` | Main package | See below |
| `tests/unit/` | Unit tests | `test_*.py` files |
| `tests/integration/` | API and sync integration | `test_api.py`, `test_sync.py` |
| `tests/e2e/` | End-to-end CLI tests | `test_rca_cli.py` |
| `docs/` | Architecture documentation | `agents.md`, `security.md` |
| `docker/copilot/` | Copilot Docker runtime image | `Dockerfile` |
| `docker/claude/` | Claude Code Docker runtime image | `Dockerfile` |

### Main Package Modules

```
src/remote_code_assistant/
├── __init__.py                 # Version from pyproject.toml
├── cli/                        # CLI entry points (Typer app)
│   ├── __init__.py            # CLI exports
│   ├── common.py              # Shared utilities: handle_errors(), mask_secret(), warn()
│   ├── main.py                # Typer app with all commands (/run, /status, /pull, etc.)
│   ├── output.py              # Colored terminal helpers (typer.secho wrappers)
│   ├── pull.py                # Legacy sync logic (deprecated in favor of client.commands.pull)
│   └── ...                    # Additional command modules
├── client/                     # Client-side functionality (local machine)
│   ├── __init__.py            # Client package init
│   ├── context.py             # CommandContext: session state, registry dispatch
│   ├── doctor.py              # /doctor health checks (standalone and session)
│   ├── http.py                # HttpClient: in-process or real HTTP calls to server
│   ├── shell.py               # TUI shell with prompt_toolkit, history file support
│   ├── tui.py                 # Comfortable terminal UI elements (status bar, etc.)
│   └── commands/              # Command implementations (diff, doctor, jobs, pull, etc.)
│       ├── checkpoint.py      # /checkpoint: server-side Git commit
│       ├── diff.py            # /diff: preview changes before pull
│       ├── pull.py           # /pull: transactional file application with backups
│       └── ...                # Other command implementations
├── config/                     # Configuration handling (TOML-based)
│   ├── __init__.py            # Public API: Settings, load_settings()
│   ├── loader.py              # Config loading with merge: env vars override TOML
│   ├── models.py              # Pydantic models: ServerSettings, ClientSettings, SecuritySettings, AgentConfig
│   └── paths.py               # Path resolution: user_config_path(), repo_root()
├── domain/                     # Domain logic and shared types
│   ├── __init__.py            # Domain package init
│   ├── enums.py               # Execution modes (MODE_EXECUTABLE), symlink kinds
│   ├── exceptions.py          # Custom exceptions: RcaError, ApplyError, ChecksumMismatchError, RollbackError, GitCommandError, ConfigurationError
│   └── models.py              # Shared domain dataclasses and Pydantic types
├── git/                        # Git wrapper utilities
│   ├── __init__.py            # Git module exports
│   └── cmd.py                 # Git command executor (subprocess with parsing)
├── security/                   # Security utilities
│   ├── __init__.py            # Security package init
│   ├── authentication.py      # TokenAuthenticator: constant-time comparison, token generation
│   └── path_validator.py     # Path validation: traversal prevention, .git rejection, symlink safety
├── server/                     # Server-side FastAPI application (remote machine)
│   ├── __init__.py            # Server package init
│   ├── agents.py              # CodingAgent ABC + CopilotAgent + ClaudeAgent + factory/credentials
│   ├── api.py                 # FastAPI routes with context managers and auth dependencies
│   ├── capabilities.py        # CapabilityService: agent availability, version probe caching
│   ├── cli.py                 # `rca server` command (FastAPI startup, TLS, lifespan handler)
│   ├── commit.py              # CommitService: checkpoint guard and HEAD validation before local server commit
│   ├── factory.py             # RuntimeFactory: builds one project's service, agents and job manager on first use
│   ├── projects.py            # FolderProjects (projects_root discovery) and ProjectRegistry (fixed, in-process)
│   ├── jobs.py                # JobManager: in-memory job storage, event streaming
│   ├── runtime.py             # DockerRuntime vs HostRuntime: workspace copy, read-only root
│   ├── startup.py             # Server init: health checks, Git repo setup
│   └── sync_app.py            # FastAPI + Uvicorn app factory (Starlette underneath)
├── sync/                       # File synchronization and snapshot logic
│   ├── __init__.py            # Sync package exports
│   ├── applier.py             # FileApplier: transactional writes, staging, checksum verification, rollback with backups
│   ├── conflicts.py           # Action types: WriteAction, DeleteAction, RenameAction
│   ├── diff.py                # Diff generation: unified diff of snapshot vs local tree
│   ├── inspector.py           # Git repo inspection: branch detection, HEAD state
│   ├── presence.py            # File existence tracking (for /status)
│   ├── service.py             # SnapshotService orchestration
│   ├── snapshot.py            # Snapshot creation: checksummed file capture
│   └── snapshot_service.py    # Consistent captures with manifest.json
├── models.py                   # Legacy/shared Pydantic models (deprecated, use config.models)
├── VERSION                     # Version string (deprecated; use pyproject.toml)
```

### Key Design Patterns

1. **Client-Server Split**  
   - **Client**: Local Git clone with Typer commands (`/run`, `/pull`, `/diff`, etc.) that call server APIs
   - **Server**: FastAPI app on remote machine managing agent jobs, checkpoints, and snapshots
   - Communication via HTTP; server never pushed, client never sends paths

2. **Transactional File Application**  
   - Pulls write to `.git/rca/backups/<timestamp>/staging/` first
   - Verify checksums before touching working tree
   - Deletes run before writes (to handle dir/file conflicts)
   - Full rollback via `os.replace()` + backup restoration on any failure

3. **Agent Interface**  
   - `CodingAgent` ABC with `prepare()`, `start()`, `cancel()`, `finish()` methods
   - Runtime abstraction (`DockerRuntime`, `HostRuntime`) isolates execution environment
   - Generic `/api/v1/agents/{agent}/execute` route replaces monolithic Copilot endpoint

4. **Snapshot Capture**  
   - Consistent file listing with SHA-256 checksums
   - Written to manifest.json alongside meta.json (transaction label, timestamp)
   - Used for /diff preview and checkpoint verification

## Agent Architecture

### Agent Interface (Extensibility Point)

RCA uses an abstract `CodingAgent` interface in [`server/agents.py`](src/remote_code_assistant/server/agents.py):

```python
class CodingAgent(ABC):
    @property
    def requires_token(self) -> bool: ...
    
    @abstractmethod
    def inspect(self) -> tuple[str, str]: ...  # version, help text
    
    @abstractmethod
    def start(self, job_id: str, arguments: list[str], token: str, stop: Event) -> Popen[bytes]: ...
    
    @abstractmethod
    def cancel(self, job_id: str) -> None: ...
    
    @abstractmethod
    def finish(self, job_id: str) -> list[str]: ...  # collected results
```

#### Runtime Implementations

1. **DockerRuntime** (default): Isolated workspace copy, read-only root, non-root user
2. **HostRuntime**: Direct execution with server account credentials (no isolation)

### Agent Capabilities Endpoint

[`server/capabilities.py`](src/remote_code_assistant/server/capabilities.py) handles `GET /api/v1/capabilities`:

- Returns agent list with `enabled`, `available`, `version`, `runtime`, `missing_flags`, `reason`
- Cache for 30s (bypassed with `?refresh=true`)
- **Never** exposes paths or secrets
- Text `reason` is scrubbed of project/home dirs and token, limited to 300 chars

## Configuration

### Client Config

Located at `~/.config/remote-code-assistant/`:

```toml
# Example configuration file
[prompt]
agent = "copilot"  # default agent name

[tui]
enabled = true      # Use prompt_toolkit for comfortable terminal
history_file = ""   # Empty: use default; or path to history file
```

### Projects (v5)

The server serves every Git repository directly inside `[server].projects_root`, named after its folder,
discovered while it runs (`server/projects.py::FolderProjects`, `discover()`); `[server].exclude` hides folders.
The client finds project `NAME` at `[client].projects_root/NAME` (default: the parent of the current clone) and
works on the project whose folder the current directory is in (`client/projects.py`). In a session `/ls` lists
the server's projects and `/use NAME` (`/use -`, `/use`) switches. `GET /api/v1/projects/{name}` returns one
project or 404 `no project with name "NAME"`; a project a limited token may not use answers the same 404.
Local commands call `CommandContext.require_local_clone()`; remote ones `require_project()`.
Tests: `ProjectRegistry` is the fixed in-process catalog (single project: name optional); `FolderProjects`
always requires the project name.

### Server Config (`server.toml`)

```toml
[server]
projects_root = "/srv/projects"   # every Git repository directly inside is a project
# exclude = ["archive-*"]

[[agents]]
name = "copilot"
enabled = true
runtime = "docker"  # or "host"
timeout = 1800      # seconds, max 3600
max_output_bytes = 2097152  # 2 MiB
max_workspace_bytes = 1073741824  # 1 GiB
max_file_bytes = 104857600  # 100 MiB
allowed_tools = "write,shell(git:*),shell(python:*),shell(pytest:*)"
```

See [`config/models.py`](src/remote_code_assistant/config/models.py) for schema. Legacy `[copilot]`,
`[producer]` / `[consumer]`, `RCA_COPILOT_*` and `GIT_SYNC_*` settings are not read.

## API Design

### Generic Agent Route (Future-Proof)

```python
POST / api / v1 / agents / {agent} / execute  # Start job with specified agent
GET / api / v1 / capabilities  # List all agents' capabilities
```

`/api/v1/agents/copilot/execute` is the `copilot` instance of the generic route. Remote checkpoints use
`/api/v1/checkpoint`; the former `/api/v1/commit` endpoint is removed. `/commit` is local only.

### Authenticated Endpoints

- Every data endpoint requires Bearer token authentication
- `/health` is unauthenticated (only returns service name and versions)
- Token authenticator in [`security/authentication.py`](src/remote_code_assistant/security/authentication.py) uses constant-time comparison

## Security Model

See [`docs/security.md`](docs/security.md) for the complete threat model. Key points:

### What's Protected

- Bearer token, minimum 16 chars, constant-time comparison
- Client never sends filesystem paths
- Paths validated against `.git`, traversal attacks
- Size limits on requests/files
- Checksum-verified, conflict-aware, transactional apply
- Token redaction in job output
- No generic execution endpoint (only agent jobs)

### Limitations

- Docker is not a hardened multi-tenant sandbox
- Host mode has no isolation
- Tool allowlists are not security boundaries
- Redaction is literal only (no encoding detection)

## Common Patterns

### Starting a Job

```python
from remote_code_assistant.models import AgentRequest

request = AgentRequest(
    prompt="TODO: implement feature",
    idempotency_key="unique-key-for-this-request",  # Prevents duplicate execution
    timeout=300,
    dry_run=True,
)

response = await jobs.start_agent("copilot", request)
```

### Checking Agent Health

```python
from remote_code_assistant.server.capabilities import CapabilityService

capabilities = service.get_capabilities()
print(f"Default agent: {capabilities.default_agent}")
for agent in capabilities.agents:
    print(f"{agent.name}: enabled={agent.enabled}, available={agent.available}")
```

### Applying Changes Safely

```python
from remote_code_assistant.sync.applier import FileApplier

applier = FileApplier(root, snapshot)
await applier.apply()  # Transactional with rollback on failure
```

## Development Workflow

### Daily Use

1. **Check health**: `rca doctor` (or `/doctor` from client)
2. **Start server**: See [`docs/agents.md`](docs/agents.md) under "Setup"
3. **Run jobs**: From client: `/run --prompt "..."` or use TUI REPL
4. **Pull changes**: `/pull` after job completes
5. **Follow logs**: `/logs <job-id>` with `--follow`

### Debugging

- Use `rca doctor --json` for structured diagnostics
- Check agent readiness: `agent.status` in [`server/agents.py`](src/remote_code_assistant/server/agents.py)
- Inspect Docker containers: `docker ps | grep rca-<job-id>`
- Enable debug logging in server config if needed

## Upgrading to v5

See [Upgrading to v5](README.md#upgrading-to-v5) and [CHANGELOG.md](CHANGELOG.md). Key changes:

- `[server].projects_root` / `[client].projects_root` replace `[server].project`, `[client].project`,
  `[client].use` and `[projects.<name>]` (removed keys fail with a migration message from `config/loader.py`)
- `/ls` replaces `/projects`; `/use NAME` switches without any mapping; `rca use`, `--use` and `--project` are removed
- Project-scoped routes always need `project` on `rca server`; access-denied projects answer 404

## Upgrading to v4

See [Upgrading to v4](README.md#upgrading-to-v4) and [CHANGELOG.md](CHANGELOG.md). Key changes:

- Agent abstraction introduced (`CodingAgent` interface)
- Host runtime added for dedicated accounts
- Improved security with path validation and token redaction
- Generic agent route replaces monolithic copilot endpoint
- Agent settings use `[agents.<name>]`; legacy configuration inputs are removed
- Deprecated `/fetch`, `/copilot`, `/job`, `/cd` and positional remote project selection are removed
- Remote checkpointing uses `/api/v1/checkpoint`; local `/commit` is the only commit command

## Testing Guidelines

### Test Structure

```
tests/
├── unit/           # Pure logic tests (no server)
│   ├── test_commands.py
│   ├── test_models.py
│   └── ...
├── integration/    # API and sync integration
│   ├── test_api.py
│   └── test_capabilities.py
└── e2e/            # Full CLI workflows
    └── test_rca_cli.py
```

### Testing Agents

Use [`tests/conftest.py`](tests/conftest.py) fixtures:

```python
from conftest import FakeAgent, make_service

agent = FakeAgent(repo, code=exit_code)
jobs = JobManager(service, agent, settings, "test-token")
```

**Test Fixtures**:  
- `repo`: Single Git repo with initial commit  
- `repo_pair`: Remote/local clone pair for sync tests
- `client_factory`: HttpClient factory using FastAPI test client  
- `isolated_config`: Ensures tests don't pick up developer's real config/env  

**Testing Strategy**:  
1. Unit tests in `tests/unit/` test pure logic (models, parsers) without server  
2. Integration tests in `tests/integration/` exercise API routes and sync logic  
3. E2E tests in `tests/e2e/` validate full CLI workflows (`/run`, `/pull`, `/checkpoint`)  

**Test Structure**:

```
tests/
├── conftest.py                # Shared fixtures (FakeAgent, repo creation)
├── unit/                      # Pure logic tests
│   ├── test_commands.py       # CLI command parsing and dispatch
│   ├── test_doctor.py         # Health check assertions
│   ├── test_models.py         # Pydantic model validation
│   └── ...
├── integration/               # API and sync tests
│   ├── test_api.py            # FastAPI route coverage
│   ├── test_capabilities.py   # Agent capability reporting
│   ├── test_sync.py           # File apply, conflict detection
│   └── ...
└── e2e/                       # Full workflow tests
    └── test_rca_cli.py        # End-to-end CLI sequences
```

**Running Tests**:

```bash
# All tests with coverage
pytest --cov --cov-report=term-missing

# Unit tests only
pytest tests/unit/

# Integration tests  
pytest tests/integration/

# Single file
pytest tests/unit/test_models.py -v
```

### CI/CD

**Local Package Build**:

```bash
python -m build              # Creates dist/*.whl and dist/*.tar.gz
pip install dist/*.whl       # Install built package for testing
```

**Minimum Versions Testing**:  
- `ci/constraints-min.txt` pins lowest supported dependency versions  
- CI job verifies all floors work together before release  

### Code Quality Gates

1. **Lint**: `ruff check src tests` (Python 3.11+, targets)
2. **Type Check**: `mypy` (ignores known debt; see `pyproject.toml`)
3. **Format**: Ruff auto-format (`ruff format`) enforces line length 120  
4. **Coverage**: pytest-cov measures coverage for CI reports  

**Configuration**:
- [pyproject.toml](pyproject.toml): ruff, mypy, pytest, coverage settings  
- `ci/constraints-min.txt`: Minimum dependency versions for compatibility testing

## Contributing Guidelines

1. Follow existing style (ruff, mypy config in [pyproject.toml](pyproject.toml))
2. Add tests for new functionality
3. Update documentation in [`docs/`](docs/)
4. Pin dependencies in [`ci/constraints-min.txt`](ci/constraints-min.txt) for compatibility testing

## Troubleshooting

### Agent not ready

Run `rca doctor`. Common issues:

- Docker not installed or daemon unreachable → Install Docker, ensure socket accessible
- Missing Copilot CLI → Run `copilot install` or set `[agents.copilot].executable`
- Token missing/expired → Set `COPILOT_GITHUB_TOKEN` env var

### Job times out

- Increase `timeout` in server config
- Review agent output with `/logs <job-id> --follow`

## Release status

RCA v6 bundles `claude` (`ClaudeAgent`, `docker/claude/Dockerfile`) alongside `copilot`, adds
`[execution].enabled_agents` and `[execution].default_agent`, and checks only enabled agents in `/doctor`;
v5 introduced `projects_root` (`/ls`, `/use`); v4 added the provider interface redesign, scoped tokens, rate
limiting, and audit logging.
See the [README](README.md#roadmap-and-known-limitations) for release milestones and current limitations.
