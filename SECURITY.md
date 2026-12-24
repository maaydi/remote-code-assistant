# Security policy

## Supported versions

Only the latest released version receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue** for a security problem. Report it privately to the maintainers, using the
repository host's private vulnerability reporting feature or another private channel the maintainers have
published. Include the affected version, a description, reproduction steps, and the impact you expect.
You will receive an acknowledgement, and fixes are released before details are made public.

## Threat model (read this before exposing a server)

Remote Code Assistant lets an authenticated client run a coding agent on the server machine and read the
resulting file changes. Treat a client token as **remote code execution on the server account, limited by the
runtime you chose**.

- **Authentication** is a single shared bearer token, compared in constant time. Anyone holding it can read the
  exposed repository and start agent jobs. Keep it out of configuration files that are shared or committed, and
  rotate it if it is exposed.
- **Transport**: plain HTTP exposes code and the token to anyone on the network path. Use HTTPS
  (`--tls-cert`/`--tls-key` on the server, `--ca-cert` on the client) or an SSH tunnel, and stop the server when
  it is not needed.
- **Docker runtime (default)** reduces the blast radius (read-only container root, non-root user, dropped
  capabilities, temporary workspace without `.git`) but is **not a hardened multi-tenant sandbox**: outbound and
  local network access are allowed, and ignored project files are visible to the agent.
- **Host runtime** has **no isolation**. The agent runs with the server account's files, credentials, Git
  metadata and network access. Use a dedicated non-administrator account and trusted clients only.
- **Tool allowlists** (`copilot.allowed_tools`) limit what the agent CLI asks permission for. They are **not a
  security boundary**: an allowed shell command can start other commands.
- **Secret redaction** removes literal occurrences of the configured tokens from captured job output. Encoded or
  transformed secrets cannot be reliably redacted.
- **File application with `/pull`** validates paths (no traversal, no writes into `.git`, no symlinked
  directories), verifies checksums, detects conflicts, and applies transactionally. Received code is never
  executed by the client.
- **Import commits only from a trusted server**. `/import-commits` uses Git's bundle validation and
  cherry-pick behavior, not the `/pull` path validator. Your locally configured Git hooks and filters may run.
- The server never pushes, never commits on its own, and exposes no generic command-execution endpoint.
  `/checkpoint` (formerly `/commit`) commits only changes the client has verified it already holds.

Do not place server credentials or sensitive files inside the exposed project directory.

The detailed threat model, the list of controls and a hardening checklist are in
[docs/security.md](docs/security.md).
