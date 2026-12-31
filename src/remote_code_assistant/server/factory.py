"""Builds the runtime of one discovered project: snapshot service, agents and job manager."""

from __future__ import annotations

import os
from pathlib import Path

from remote_code_assistant.cli.common import warn
from remote_code_assistant.config import AgentConfig, Settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.agents import (
    _FACTORIES,
    AgentRegistry,
    create_agent_instance,
    provider_token_vars,
    resolve_agent_token,
    resolve_default_agent,
)
from remote_code_assistant.server.jobs import JobManager, JobSlots
from remote_code_assistant.server.operations import Operations
from remote_code_assistant.server.projects import ProjectRuntime, ProjectSpec
from remote_code_assistant.server.runtime import create_runtime
from remote_code_assistant.sync.snapshot_service import SnapshotService


class RuntimeFactory:
    """Called by :class:`~remote_code_assistant.server.projects.FolderProjects` the first time a project is used.

    Everything that does not depend on the project (agent settings, their tokens, the server-wide job slots) is
    worked out once, here; host-runtime warnings are therefore printed once, at startup.
    """

    def __init__(self, settings: Settings, secret: str | None, ops: Operations, projects_root: Path) -> None:
        self.settings = settings
        self.secret = secret
        self.ops = ops
        self.slots = JobSlots(settings.execution.max_concurrent_jobs)
        self.configs = [config for config in settings.agents if config.enabled]
        self.agent_settings = {config.name: config.execution_settings() for config in self.configs}
        # Projects are built on first use; a provider without an adapter must still stop the server at startup.
        unknown = [config.name for config in self.configs if config.name not in _FACTORIES]
        if unknown:
            raise ConfigurationError(
                f"Unknown agent type: {', '.join(unknown)}; register a provider adapter before startup"
            )
        self.agent_tokens: dict[str, str | None] = {}
        self.agent_token_envs: dict[str, str] = {}
        self.extra_secrets: list[str] = []
        for name, execution in self.agent_settings.items():
            if execution.runtime == "host":
                warn(
                    f"{name} host execution has no isolation: the agent can access the "
                    "server account's files, credentials, Git metadata, and network."
                )
            token, token_env = resolve_agent_token(name, runtime=execution.runtime)
            self.agent_tokens[name] = token
            self.agent_token_envs[name] = token_env
            for variable in provider_token_vars(name, runtime=execution.runtime):
                value = os.environ.get(variable)
                if value:
                    self.extra_secrets.append(value)
        if self.configs:
            root = projects_root.resolve()
            for path in (settings.config_file, settings.server.tls_cert, settings.server.tls_key):
                if path and path.expanduser().resolve().is_relative_to(root):
                    raise ConfigurationError(
                        "server configuration and TLS files must be outside the projects root"
                    )

    def __call__(self, spec: ProjectSpec) -> ProjectRuntime:
        server = self.settings.server
        service = SnapshotService(
            spec.root,
            max_file_bytes=server.max_file_bytes,
            max_total_bytes=server.max_total_bytes,
            cache_ttl_seconds=server.cache_ttl_seconds,
        )
        jobs = None
        default: str | None = None
        if self.configs:
            forbidden = tuple(
                dict.fromkeys(
                    value for value in (self.secret, *self.agent_tokens.values(), *self.extra_secrets) if value
                )
            )
            registry = AgentRegistry()
            for config in self.configs:
                execution = self.agent_settings[config.name]
                runtime = create_runtime(
                    service.root, execution, forbidden_secrets=forbidden, token_env=self.agent_token_envs[config.name],
                )
                registry.register(create_agent_instance(config, runtime, execution), name=config.name)
            default = resolve_default_agent(self.agent_settings, self.settings.execution.default_agent)
            agent = registry.get(default)
            assert agent is not None
            jobs = JobManager(
                service, agent, self.agent_settings[default], self.agent_tokens[default],
                store=self.ops.store_for(spec), notifier=self.ops.notifier_for(spec.name), name=spec.name,
                slots=self.slots, registry=registry, agent_settings=self.agent_settings,
                agent_tokens=self.agent_tokens, redact_secrets=forbidden,
            )
        fallback = jobs.settings if jobs is not None else AgentConfig(name="copilot", enabled=False)
        return ProjectRuntime(
            spec.name, service, jobs, fallback, tuple(self.settings.agents),
            default_agent=default or self.settings.execution.default_agent,
        )
