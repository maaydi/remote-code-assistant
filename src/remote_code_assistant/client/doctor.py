"""Ordered health checks behind ``/doctor`` and ``rca doctor``.

Nothing here prints. :func:`run_checks` returns a :class:`DoctorReport`; the command renders it as text or
JSON. Every check yields exactly one :class:`Check`, so the report always has the same shape: a check that
cannot run (the server is down, so its token cannot be tested) is reported as ``skip``, never omitted.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from remote_code_assistant import __version__
from remote_code_assistant.cli.common import url_is_plaintext_remote
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.projects import check_local_clone, folder_name, project_from_folder
from remote_code_assistant.domain.exceptions import (
    AuthenticationError,
    ConfigurationError,
    GitCommandError,
    NotAGitRepositoryError,
    ServerError,
    ServerUnavailableError,
)
from remote_code_assistant.domain.models import API_VERSION, HealthResponse
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.models import AgentCapability, CapabilitiesResponse

Status = Literal["ok", "warn", "fail", "skip"]
LEGACY_BACKUPS = ("git-sync", "backups")  # where 2.x pulls kept their backups, inside the Git directory


@dataclass(frozen=True)
class Check:
    id: str  # stable, for scripts reading --json
    title: str
    status: Status
    detail: str
    hint: str | None = None  # what to do about it; absent when there is nothing to do


@dataclass(frozen=True)
class DoctorReport:
    checks: list[Check]
    client_version: str
    server_url: str | None
    server_version: str | None = None
    server_started_at: datetime | None = None
    server_persistent_jobs: bool = False
    @property
    def ok(self) -> bool:
        """Warnings are fine; any failed check is not."""
        return all(check.status != "fail" for check in self.checks)

    def to_dict(self) -> dict[str, Any]:
        started = self.server_started_at
        return {
            "ok": self.ok,
            "client_version": self.client_version,
            "server": None if self.server_url is None else {
                "url": self.server_url,
                "version": self.server_version,
                "started_at": started.isoformat() if started else None,
            },
            "checks": [
                {"id": c.id, "title": c.title, "status": c.status, "detail": c.detail, "hint": c.hint}
                for c in self.checks
            ],
        }


def run_checks(
    *,
    client: HttpClient | None,
    server_url: str | None,
    verify_tls: bool,
    projects_root: Path,
    here: Path | None = None,
    client_version: str = __version__,
) -> DoctorReport:
    """Run every check in order. ``client`` is ``None`` when no server URL is configured.

    ``projects_root`` is this machine's projects folder. A session has selected its project already (or none);
    a standalone run takes the project whose folder ``here`` (the current directory) is in.
    """
    return _Run(client, server_url, verify_tls, projects_root, here, client_version).run()


# ----------------------------------------------------------------------- helpers
def _skip(check_id: str, title: str, why: str) -> Check:
    return Check(check_id, title, "skip", f"skipped: {why}")


def _major_minor(version: str) -> tuple[int, int] | None:
    match = re.match(r"(\d+)\.(\d+)", version)
    return (int(match[1]), int(match[2])) if match else None


# The package is not on a package index: an upgrade means installing a newer checkout or wheel.
_UPGRADE_HOW = "update the checkout and run `pip install -U .`, or install the newer wheel"


def _agent_hint(agent: AgentCapability) -> str:
    reason = agent.reason or ""
    if agent.name == "claude":
        if agent.missing_flags:
            return (
                "Upgrade the Claude Code CLI the server uses. Docker: rebuild the image with a newer "
                "--build-arg CLAUDE_CODE_VERSION. Host: update the executable."
            )
        if "ANTHROPIC_API_KEY" in reason or "CLAUDE_CODE_OAUTH_TOKEN" in reason:
            return "Set ANTHROPIC_API_KEY (or CLAUDE_CODE_OAUTH_TOKEN) in the server's environment and restart the server."
        if agent.runtime == "host":
            return (
                "Install the native Claude Code CLI on the server, run `claude auth login` once as the server's "
                "account, or point [agents.claude].executable at it."
            )
        return (
            "Start Docker on the server and build the image: docker build -t rca-claude:latest docker/claude "
            "(also set ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN in the server's environment)."
        )
    if agent.name == "copilot":
        if agent.missing_flags:
            return (
                "Upgrade the Copilot CLI the server uses. Docker: rebuild the image with a newer "
                "--build-arg COPILOT_VERSION. Host: update the executable."
            )
        if "COPILOT_GITHUB_TOKEN" in reason:
            return "Set COPILOT_GITHUB_TOKEN in the server's environment and restart the server."
        if agent.runtime == "host":
            return (
                "Install the native Copilot CLI on the server, run `copilot login` once as the server's account, "
                "or point copilot.executable at it."
            )
        return (
            "Start Docker on the server and build the image: docker build -t rca-copilot:latest docker/copilot "
            "(also set COPILOT_GITHUB_TOKEN in the server's environment)."
        )
    token_var = f"{agent.name.upper()}_TOKEN"
    if agent.missing_flags:
        return f"Upgrade the {agent.name} CLI on the server so it supports the required options."
    if token_var in reason:
        return f"Set {token_var} in the server's environment and restart the server."
    return f"Ensure the {agent.name} {agent.runtime or 'docker'} runtime is installed and ready on the server."


@dataclass
class _Run:
    client: HttpClient | None
    server_url: str | None
    verify_tls: bool
    projects_root: Path
    here: Path | None
    client_version: str
    health: HealthResponse | None = None
    authorized: bool = False
    projects: list[str] = field(default_factory=list)
    project_chosen: bool = False
    capabilities: CapabilitiesResponse | None = None
    capabilities_error: str | None = None
    local_root: Path | None = None

    def run(self) -> DoctorReport:
        server = self._server()
        token = self._token()
        project = self._project()
        if self.project_chosen:
            self._load_capabilities()  # needs the project: each one has its own agent and limits
        tls = self._tls()
        version = self._version()
        root = self._projects_root()
        git = self._git()  # before the repository check, which needs to know whether git exists
        repo = self._repository(git)
        agent = self._agent()
        remote = self._remote_tree()
        checks = [server, token, project, tls, version, root, repo, git, agent, remote]
        backups = self._old_backups()
        if backups is not None:
            checks.append(backups)
        caps = self.capabilities
        return DoctorReport(
            checks=checks,
            client_version=self.client_version,
            server_url=self.server_url,
            server_version=self.health.version if self.health else None,
            server_started_at=caps.started_at if caps else None,
            server_persistent_jobs=bool(caps and caps.persistent_jobs),
        )

    # 1 ---------------------------------------------------------------- server
    def _server(self) -> Check:
        title = "Server reachable"
        if self.client is None or not self.server_url:
            return Check(
                "server", title, "fail", "no server URL is configured",
                "Pass --server URL, set RCA_SERVER_URL, or run: rca init --server-url URL",
            )
        try:
            self.health = self.client.health()
        except ServerUnavailableError as exc:
            return Check(
                "server", title, "fail", str(exc),
                "Is `rca server` running? Check the host and port in the URL, the server's --host bind "
                "address, and any firewall between the two machines.",
            )
        except ServerError as exc:
            return Check(
                "server", title, "fail", str(exc),
                "The address answers but not like a Remote Code Assistant server of this version; check the URL.",
            )
        return Check("server", title, "ok", f"{self.server_url} answers ({self.health.service} {self.health.version})")

    # 2 ----------------------------------------------------------------- token
    def _token(self) -> Check:
        title = "Token accepted"
        if self.client is None or self.health is None:
            return _skip("token", title, "server not reachable")
        try:
            projects = self.client.projects().projects
        except AuthenticationError as exc:
            return Check(
                "token", title, "fail", str(exc),
                "Use the same RCA_TOKEN on both machines. A server started without a token prints a one-time "
                "token on startup.",
            )
        except ServerError as exc:
            return Check("token", title, "fail", str(exc), "Re-run /doctor; if it persists, check the server log.")
        self.authorized = True
        self.projects = list(projects)
        return Check("token", title, "ok", f"token accepted; the server exposes {', '.join(projects) or 'no project'}")

    def _load_capabilities(self) -> None:
        assert self.client is not None
        try:
            self.capabilities = self.client.capabilities(refresh=True)  # fresh: a fix must show up now
        except ServerError as exc:
            self.capabilities_error = str(exc)

    # 2b ----------------------------------------------------------------- project
    def _project(self) -> Check:
        """The project the other checks look at."""
        title = "Project selected"
        if not self.authorized or self.client is None:
            return _skip("project", title, "needs a reachable server and an accepted token")
        if self.client.metadata.project is None and self.here is not None:  # a session has chosen already
            self.client.metadata.project = project_from_folder(self.projects_root, self.here, self.projects)
        name = self.client.metadata.project
        if name is None:
            folder = folder_name(self.projects_root, self.here) if self.here is not None else None
            detail = (
                f'no project with name "{folder}" on the server' if folder is not None else "no project selected"
            )
            return Check(
                "project", title, "warn", detail,
                f"Run rca from inside a project's clone ({self.projects_root}/NAME), or switch in a session with "
                "/use NAME. rca ls lists the server's projects.",
            )
        self.project_chosen = True
        return Check("project", title, "ok", f"{name} -> {self.projects_root / name}")

    # 2c ----------------------------------------------------------- projects root
    def _projects_root(self) -> Check:
        title = "Projects root"
        root = self.projects_root
        if not root.is_dir():
            return Check(
                "projects_root", title, "fail", f"{root} does not exist",
                "Set [client].projects_root to the folder that holds your clones (project NAME is "
                "<projects_root>/NAME), or run rca from inside one of them.",
            )
        cloned = [name for name in self.projects if (root / name).is_dir()]
        if not self.authorized:
            return Check("projects_root", title, "ok", str(root))
        return Check(
            "projects_root", title, "ok", f"{root} ({len(cloned)} of the server's {len(self.projects)} projects here)"
        )

    # 3 ------------------------------------------------------------------- tls
    def _tls(self) -> Check:
        title = "Transport security"
        if not self.server_url:
            return _skip("tls", title, "no server URL")
        problems = []
        if url_is_plaintext_remote(self.server_url):
            problems.append("plain HTTP to a non-loopback host: the token and your source code travel unencrypted")
        if not self.verify_tls:
            problems.append("TLS certificate verification is disabled (--insecure)")
        if problems:
            return Check(
                "tls", title, "warn", "; ".join(problems),
                "Serve over HTTPS (server --tls-cert/--tls-key, client --ca-cert for a private CA) or use an "
                "SSH tunnel.",
            )
        if self.server_url.startswith("https://"):
            return Check("tls", title, "ok", "HTTPS with certificate verification")
        return Check("tls", title, "ok", "plain HTTP, but only to this machine (loopback)")

    # 4 ---------------------------------------------------------------- version
    def _version(self) -> Check:
        title = "Versions compatible"
        if self.health is None:
            return _skip("version", title, "server not reachable")
        server = self.health.version
        summary = f"client {self.client_version}, server {server}"
        if self.health.api_version != API_VERSION:
            return Check(
                "version", title, "fail", f"{summary}; API {self.health.api_version} vs {API_VERSION}",
                f"Upgrade the older side so both speak the same API: {_UPGRADE_HOW}.",
            )
        mine, theirs = _major_minor(self.client_version), _major_minor(server)
        if mine is None or theirs is None:
            return Check("version", title, "warn", f"cannot compare versions ({summary})")
        if mine == theirs:
            return Check("version", title, "ok", summary)
        older = "server" if theirs < mine else "client"
        hint = f"Upgrade the {older}: {_UPGRADE_HOW}."
        return Check("version", title, "fail" if mine[0] != theirs[0] else "warn", summary, hint)

    # 5, 6 ---------------------------------------------------------------- git
    def _git(self) -> Check:
        title = "Local Git"
        try:
            result = subprocess.run(
                ["git", "--version"], capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return Check(
                "git", title, "fail", f"cannot run git: {exc}",
                "Install Git and make sure `git` is on your PATH.",
            )
        if result.returncode:
            return Check("git", title, "fail", result.stderr.strip() or "git --version failed",
                         "Reinstall Git and make sure `git` is on your PATH.")
        return Check("git", title, "ok", result.stdout.strip())

    def _repository(self, git: Check) -> Check:
        """The selected project's clone (``<projects_root>/NAME``). Missing is a warning: remote commands work."""
        title = "Local Git working tree"
        if git.status == "fail":
            return _skip("local_repo", title, "git is not available")
        name = self.client.metadata.project if self.client is not None else None
        if not self.project_chosen or name is None:
            return _skip("local_repo", title, "no project selected")
        clone = self.projects_root / name
        if not clone.is_dir():
            return Check(
                "local_repo", title, "warn", f"project {name!r} has no local clone yet ({clone})",
                f"Clone or copy the project to {clone} before /pull, /diff or /status; /run, /jobs and /logs "
                "work without it.",
            )
        try:
            root = check_local_clone(clone, name)
        except (ConfigurationError, NotAGitRepositoryError) as exc:
            return Check("local_repo", title, "fail", str(exc), f"Make {clone} a Git working tree (git init or clone).")
        self.local_root = root
        branch = gitcmd.current_branch(root)
        return Check("local_repo", title, "ok", f"{root} (branch {branch or 'detached HEAD'})")

    # 7 ------------------------------------------------------------------ agent
    def _agent(self) -> Check:
        title = "Agent"
        if not self.authorized:
            return _skip("agent", title, "needs a reachable server and an accepted token")
        if not self.project_chosen:
            return _skip("agent", title, "no project selected")
        caps = self.capabilities
        if caps is None:
            return Check(
                "agent", title, "warn",
                f"the server does not report its agents ({self.capabilities_error})",
                "Upgrade the server to the same version as this client.",
            )
        enabled = [a for a in caps.agents if a.enabled]
        if not enabled:
            default = next((a for a in caps.agents if a.name == caps.default_agent), None)
            if default is None:
                return Check(
                    "agent", title, "warn",
                    f"the default agent {caps.default_agent!r} is disabled or not configured",
                    "Enable an agent in [agents] or [execution].enabled_agents on the server. /status and /pull work without it.",
                )
            return Check(
                "agent", title, "warn", f"{default.name} is disabled on the server: {default.reason}",
                "Enable it in [agents] section of the server's configuration or [execution].enabled_agents. /status and /pull work without it.",
            )
        broken = [a for a in enabled if not a.available]
        if broken:
            details = []
            hints = []
            for agent in broken:
                runtime = f" ({agent.runtime})" if agent.runtime else ""
                flags = f"; missing options: {', '.join(agent.missing_flags)}" if agent.missing_flags else ""
                details.append(f"{agent.name}{runtime} is not ready: {agent.reason or 'unavailable'}{flags}")
                hints.append(_agent_hint(agent))
            return Check("agent", title, "fail", "; ".join(details), " ".join(dict.fromkeys(hints)))
        if len(enabled) == 1:
            agent = enabled[0]
            runtime = f" ({agent.runtime})" if agent.runtime else ""
            version = f" {agent.version}" if agent.version else ""
            return Check("agent", title, "ok", f"{agent.name}{version}{runtime} is ready")
        ready = []
        for agent in enabled:
            runtime = f" ({agent.runtime})" if agent.runtime else ""
            version = f" {agent.version}" if agent.version else ""
            ready.append(f"{agent.name}{version}{runtime}")
        return Check("agent", title, "ok", f"{', '.join(ready)} are ready")

    # 8 -------------------------------------------------------------- remote tree
    def _remote_tree(self) -> Check:
        title = "Remote working tree"
        if not self.authorized or self.client is None:
            return _skip("remote_tree", title, "needs a reachable server and an accepted token")
        if not self.project_chosen:
            return _skip("remote_tree", title, "no project selected")
        try:
            summary = self.client.status()
        except ServerError as exc:
            return Check("remote_tree", title, "fail", str(exc), "Check the server log for the Git error.")
        branch = summary.repository.branch or "detached HEAD"
        count = len(summary.files)
        if count == 0:
            return Check("remote_tree", title, "ok", f"clean (branch {branch})")
        return Check("remote_tree", title, "ok", f"{count} pending change(s) on branch {branch}; /status lists them")

    # 9 ------------------------------------------------------------ old backups
    def _old_backups(self) -> Check | None:
        """Backups written by a 2.x pull. Nothing reads them any more; only listed when they exist."""
        if self.local_root is None:
            return None
        try:
            folder = gitcmd.git_dir(self.local_root).joinpath(*LEGACY_BACKUPS)
            entries = sorted(folder.iterdir()) if folder.is_dir() else []
        except (OSError, GitCommandError):  # informational only: never let it break the report
            return None
        if not entries:
            return None
        return Check(
            "old_backups", "Old backups", "ok",
            f"{len(entries)} backup(s) from a 2.x pull in {folder}; new backups go to .git/rca/backups",
            "Nothing reads the old folder any more; delete it once you no longer need those backups.",
        )
