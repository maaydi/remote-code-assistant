"""/info: where this session is connected, and what the server and its agent can do."""

from __future__ import annotations

from datetime import UTC

from remote_code_assistant import __version__
from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import human_size, url_is_plaintext_remote
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import AuthenticationError, ServerError, ServerUnavailableError
from remote_code_assistant.models import AgentCapability, CapabilitiesResponse


def transport_label(url: str, verify_tls: bool = True) -> str:
    if url.startswith("https://"):
        return "HTTPS" if verify_tls else "HTTPS, certificate NOT verified"
    return "HTTP - trusted network only" if url_is_plaintext_remote(url) else "HTTP, loopback"


def load_capabilities(context: CommandContext, *, fresh: bool = False) -> CapabilitiesResponse | None:
    """What the server reports about itself, remembered for the session unless ``fresh``.

    ``None`` means no project is selected (capabilities are per project), or the server is too old to have the
    route. Unreachable servers and rejected tokens are errors, not an absent answer.
    """
    if context.project is None:
        return None
    if context.capabilities is not None and not fresh:
        return context.capabilities
    try:
        context.capabilities = context.connection.capabilities()
    except (ServerUnavailableError, AuthenticationError):
        raise
    except ServerError:
        return None
    return context.capabilities


def default_agent(capabilities: CapabilitiesResponse) -> AgentCapability | None:
    return next((a for a in capabilities.agents if a.name == capabilities.default_agent), None)


def _format_agent(agent: AgentCapability, *, is_default: bool = False) -> str:
    dot = output.separator()
    runtime = f" ({agent.runtime})" if agent.runtime else ""
    suffix = " [default]" if is_default else ""
    if not agent.enabled:
        return f"{agent.name}{dot}disabled on the server{suffix}"
    if not agent.available:
        flags = f"; missing options {', '.join(agent.missing_flags)}" if agent.missing_flags else ""
        return f"{agent.name}{runtime}{dot}not ready: {agent.reason or 'unavailable'}{flags}{suffix}"
    version = f" {agent.version}" if agent.version else ""
    return f"{agent.name}{version}{runtime}{dot}ready{suffix}"


def agent_summary(capabilities: CapabilitiesResponse | None, *, project: str | None = "") -> str:
    """One line such as ``copilot 1.0.114 (docker) · ready`` for the banner and /info.

    ``project`` is ``None`` when no project is selected: agents are per project, so there is nothing to say yet.
    """
    if project is None:
        return "depends on the project; select one with /use NAME"
    if capabilities is None:
        return "unknown (this server does not report its agents)"
    agent = default_agent(capabilities)
    if agent is None:
        return f"{capabilities.default_agent} (not configured)"
    return _format_agent(agent)


class Info(Command):
    def command(self) -> str:
        return "/info"

    def group(self) -> str:
        return "Session"

    def documentation(self) -> str:
        return (
            "/info - Show the connection (URL, TLS), versions, project, its clone here, and whether the server's "
            "agent is ready. Example: /info"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parse("/info", arguments)
        connection = context.connection
        health = connection.health()
        capabilities = load_capabilities(context, fresh=True)
        dot = output.separator()
        rows = [
            ("Server", f"{connection.base_url}   ({transport_label(connection.base_url, context.verify_tls)})"),
            ("Version", f"server {health.version}{dot}client {__version__}{dot}API {health.api_version}"),
        ]
        if capabilities is not None:
            started = capabilities.started_at.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
            if capabilities.persistent_jobs:
                rows.append(("Started", f"{started}   (job history is kept across restarts)"))
            else:
                rows.append(("Started", f"{started}   (job history is cleared when the server restarts)"))
            if capabilities.token_name:
                only = f"{dot}projects: {', '.join(capabilities.token_projects)}" if capabilities.token_projects else ""
                rows.append((
                    "Token", f"{capabilities.token_name}{dot}scopes: {', '.join(capabilities.scopes) or 'none'}{only}",
                ))
        if context.project is None:
            rows.append(("Project", "none selected   (/ls lists them, /use NAME switches)"))
        else:
            rows.append(("Project", f"{context.project}  ->  {context.local_project}"))
        rows.append(("Root", f"{context.projects_root}   (this machine's projects folder)"))
        others = [name for name in context.projects if name != context.project]
        if others:
            rows.append(("Others", f"{', '.join(others)}   (/use NAME to switch)"))
        if context.project is not None and capabilities is not None and len(capabilities.agents) > 1:
            for index, agent in enumerate(capabilities.agents):
                label = "Agents" if index == 0 else ""
                rows.append((label, _format_agent(agent, is_default=agent.name == capabilities.default_agent)))
        else:
            rows.append(("Agent", agent_summary(capabilities, project=context.project)))
        if capabilities is not None:
            limits = capabilities.limits
            parallel = f"{dot}{limits.max_concurrent_jobs} jobs at once" if limits.max_concurrent_jobs > 1 else ""
            rows.append((
                "Limits",
                f"timeout {limits.timeout}s (max {limits.max_timeout}s){dot}"
                f"output {human_size(limits.max_output_bytes)}{dot}{limits.max_jobs} jobs kept{parallel}",
            ))
        for label, value in rows:
            output.echo(f"  {label:<9}{value}")
