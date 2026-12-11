"""Server command and configuration adapter."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Annotated

import typer

from remote_code_assistant.cli.common import handle_errors, report_deprecations, warn
from remote_code_assistant.config import load_settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.agents import AgentRegistry, create_agent_instance
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.jobs import JobManager, JobSlots
from remote_code_assistant.server.projects import ProjectRegistry, ProjectRuntime
from remote_code_assistant.server.runtime import create_runtime
from remote_code_assistant.server.startup import serve


@handle_errors
def server(
    ctx: typer.Context,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Repository to expose (one project; several: [projects.NAME] in the configuration).")] = None,
    host: Annotated[str | None, typer.Option(help="Bind address (default: 127.0.0.1).")] = None,
    port: Annotated[int | None, typer.Option(help="TCP port (default: 8765).")] = None,
    token: Annotated[str | None, typer.Option(help="Shared token; prefer RCA_TOKEN.")] = None,
    config: Annotated[Path | None, typer.Option("--config", "-c")] = None,
    tls_cert: Annotated[Path | None, typer.Option(help="HTTPS certificate (PEM).")] = None,
    tls_key: Annotated[Path | None, typer.Option(help="HTTPS private key (PEM).")] = None,
    max_request_bytes: Annotated[int | None, typer.Option()] = None,
    max_file_bytes: Annotated[int | None, typer.Option()] = None,
    max_total_bytes: Annotated[int | None, typer.Option()] = None,
    copilot_runtime: Annotated[str | None, typer.Option("--copilot-runtime", help="docker (default) or host (no isolation).")] = None,
    copilot_executable: Annotated[str | None, typer.Option("--copilot-executable", help="Host Copilot native executable.")] = None,
    log_level: Annotated[str, typer.Option()] = "info",
    state_dir: Annotated[Path | None, typer.Option("--state-dir", help="Where jobs and the audit log are kept.")] = None,
    tokens_file: Annotated[Path | None, typer.Option("--tokens-file", help="Named, scoped tokens (see rca token).")] = None,
) -> None:
    """Serve one or more Git projects on the remote machine."""
    parent = ctx.obj or {}
    inherited_token = parent.get("overrides", {}).get("security", {}).get("token")
    settings = load_settings(config or parent.get("config"), {
        "server": {
            "project": project, "host": host, "port": port, "tls_cert": tls_cert, "tls_key": tls_key,
            "max_request_bytes": max_request_bytes, "max_file_bytes": max_file_bytes,
            "max_total_bytes": max_total_bytes, "state_dir": state_dir,
        },
        "security": {"token": token if token is not None else inherited_token, "tokens_file": tokens_file},
        "copilot": {"runtime": copilot_runtime, "executable": copilot_executable},
    })
    report_deprecations(settings)

    def app_factory(services, secret, *, max_request_bytes, tls, ops):
        """``services`` maps each project's name to its snapshot service."""
        slots = JobSlots(settings.execution.max_concurrent_jobs)
        configs = [config for config in settings.agents if config.enabled]
        agent_settings = {config.name: config.execution_settings(settings.copilot) for config in configs}
        agent_tokens = {}
        for name, execution in agent_settings.items():
            variable = "COPILOT_GITHUB_TOKEN" if name == "copilot" else f"{name.upper()}_TOKEN"
            agent_tokens[name] = os.environ.get(variable)
            if execution.runtime == "host":
                warn(
                    f"{name} host execution has no isolation: the agent can access the "
                    "server account's files, credentials, Git metadata, and network."
                )
                if name == "copilot":
                    agent_tokens[name] = agent_tokens[name] or os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if configs:
            for service in services.values():
                for path in (settings.config_file, settings.server.tls_cert, settings.server.tls_key):
                    if path and path.expanduser().resolve().is_relative_to(service.root.resolve()):
                        raise ConfigurationError(
                            "server configuration and TLS files must be outside the served projects"
                        )
        runtimes = []
        for name, service in services.items():
            jobs = None
            if configs:
                registry = AgentRegistry()
                for config in configs:
                    execution = agent_settings[config.name]
                    runtime = create_runtime(
                        service.root, execution,
                        forbidden_secrets=tuple(value for value in (secret, *agent_tokens.values()) if value),
                        token_env="COPILOT_GITHUB_TOKEN" if config.name == "copilot" else f"{config.name.upper()}_TOKEN",
                    )
                    registry.register(create_agent_instance(config, runtime, execution), name=config.name)
                default = "copilot" if "copilot" in agent_settings else configs[0].name
                agent = registry.get(default)
                assert agent is not None
                jobs = JobManager(
                    service, agent, agent_settings[default], agent_tokens[default],
                    store=ops.stores.get(name), notifier=ops.notifiers.get(name), name=name, slots=slots,
                    registry=registry, agent_settings=agent_settings, agent_tokens=agent_tokens,
                )
            runtimes.append(ProjectRuntime(name, service, jobs, settings.copilot, tuple(settings.agents)))
        return create_app(
            ProjectRegistry(runtimes), secret, max_request_bytes=max_request_bytes, tls=tls,
            tokens=ops.tokens, audit=ops.audit, rate_limit_per_minute=ops.rate_limit_per_minute,
            agents=settings.agents,
        )

    serve(settings, log_level, app_factory=app_factory)
