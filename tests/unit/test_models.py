import base64
import hashlib

import pytest
from pydantic import ValidationError

from remote_code_assistant.config.models import AgentConfig, Settings
from remote_code_assistant.config.paths import DEFAULT_REGISTRY_IMAGE
from remote_code_assistant.domain.enums import FileOperation
from remote_code_assistant.domain.exceptions import ChecksumMismatchError
from remote_code_assistant.domain.models import FileChange


def _change(data: bytes, **overrides) -> FileChange:
    fields = dict(
        path="a.bin",
        operation=FileOperation.ADDED,
        mode="100644",
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
        oid="0" * 40,
        content=base64.b64encode(data).decode(),
        encoding="base64",
    )
    fields.update(overrides)
    return FileChange(**fields)


# ============================================================================
# Phase 1: Agent Configuration Tests (R6 Multi-Agent Support)
# ============================================================================
# These tests validate the core AgentConfig model and its integration with Settings:
# - test_agent_config_required_fields: Ensures 'name' is required and optional fields have defaults.
# - test_agent_config_defaults: Verifies default values (enabled=True, timeout=1800)
#   and that runtime=None with missing image triggers the default registry image.
# - test_settings_agents_field: Confirms Settings.agents is properly typed as list[AgentConfig]
#   and can store multiple agents. This validates the container for multi-agent configuration.
# - test_duplicate_agent_names_rejected: Ensures unique name constraint via model validator
#   to prevent conflicting agent configurations in a single setup.


def test_agent_config_required_fields():
    """Agent names are required; runtime and tool allowlists are optional."""
    with pytest.raises(ValidationError, match="missing"):
        AgentConfig(timeout=1800)  # type: ignore[call-arg]

    agent = AgentConfig(name="claude", enabled=True)
    assert agent.name == "claude"
    assert agent.enabled is True
    assert agent.runtime is None


def test_agent_config_defaults():
    """Test that default values are applied correctly to AgentConfig.

    R6 spec defaults per agent configuration:
    - enabled = True (agent is available by default)
    - timeout = 1800 seconds (30 minutes default job timeout)
    - max_timeout = 3600 seconds (hard limit for any agent)
    - runtime=None means use the Docker registry default image

    The model validator fills in the default image when runtime is not specified.
    """
    config = AgentConfig(
        name="test-agent",
        allowed_tools="write,shell(git:*)",
    )

    assert config.enabled is True, "enabled should default to True"
    assert config.timeout == 1800, "timeout should default to 1800 seconds"
    assert config.max_timeout == 3600, "max_timeout should default to 3600 seconds"

    # When runtime is None (default), image can be set after name/image are provided
    # Create with explicit Docker runtime and no image - validator should fill it in
    config_with_docker = AgentConfig(
        name="test-docker",
        allowed_tools="write,shell(*)",
        runtime="docker",
    )

    assert config_with_docker.image is not None, "image should be set from default registry when runtime='docker'"
    assert "ghcr.io/rca-agents" in config_with_docker.image, f"default image should use {DEFAULT_REGISTRY_IMAGE}"


def test_decodes_binary_and_empty_content():
    assert _change(b"\x00\xff\x10").decoded_content() == b"\x00\xff\x10"
    assert _change(b"").decoded_content() == b""


def test_detects_checksum_mismatch():
    tampered = base64.b64encode(b"evil").decode()
    with pytest.raises(ChecksumMismatchError, match="checksum"):
        _change(b"good", content=tampered).decoded_content()


def test_detects_size_mismatch_and_invalid_base64():
    with pytest.raises(ChecksumMismatchError, match="size"):
        _change(b"abc", size=4).decoded_content()
    with pytest.raises(ChecksumMismatchError, match="base64"):
        _change(b"abc", content="!!not base64!!").decoded_content()


def test_validation_of_operation_specific_fields():
    with pytest.raises(ValidationError):
        _change(b"x", operation=FileOperation.RENAMED)  # missing old_path
    with pytest.raises(ValidationError):
        _change(b"x", content=None)  # added without content
    with pytest.raises(ValidationError):
        _change(b"x", mode="160000")  # submodules are not transferable
    deleted = FileChange(path="gone.txt", operation=FileOperation.DELETED, base_oid="1" * 40)
    assert deleted.content is None


def test_settings_agents_field():
    """Verify Settings.agents is properly typed as list[AgentConfig].

    This test ensures that:
    - The 'agents' field exists on Settings
    - It accepts multiple AgentConfig instances
    - Agents can be added dynamically to the configuration

    This enables multi-agent workflows where different agents handle
    different tool sets or have different runtime requirements.
    """
    # Create two distinct agent configurations
    agent1 = AgentConfig(
        name="code-completion",
        allowed_tools="write,shell(python:*)",
    )

    agent2 = AgentConfig(
        name="linting",
        enabled=False,  # disabled by default
        allowed_tools="write,shell(npm:*),shell(lint:*)",
    )

    settings = Settings(agents=[agent1, agent2])

    assert isinstance(settings.agents, list), "agents field must be a list"
    assert len(settings.agents) == 2, "should store multiple agents"
    assert type(settings.agents[0]).__name__ == "AgentConfig", "first agent should be AgentConfig instance"
    assert type(settings.agents[1]).__name__ == "AgentConfig", "second agent should be AgentConfig instance"


def test_duplicate_agent_names_rejected():
    """Only duplicate enabled agent names are ambiguous."""
    disabled = Settings(
        agents=[
            AgentConfig(name="claude", enabled=False),
            AgentConfig(name="claude", enabled=False),
        ]
    )
    assert len(disabled.agents) == 2

    with pytest.raises(ValidationError, match="Duplicate enabled agent"):
        Settings(
            agents=[
                AgentConfig(name="claude", enabled=True),
                AgentConfig(name="claude", enabled=True),
            ]
        )


def test_agent_names_must_be_lowercase():
    with pytest.raises(ValidationError, match="lowercase"):
        AgentConfig(name="Claude", allowed_tools="write")


def test_agent_timeout_cannot_exceed_max_timeout():
    with pytest.raises(ValidationError, match="cannot exceed"):
        AgentConfig(name="claude", timeout=4000, max_timeout=3600)


@pytest.mark.parametrize("table", [
    {"claude": {"name": "copilot"}},
    {"claude": "not a table"},
])
def test_agent_tables_reject_conflicting_names_and_invalid_values(table):
    with pytest.raises(ValidationError, match="table"):
        Settings(agents=table)


def test_agent_configuration_round_trip_preserves_execution_settings(tmp_path):
    from remote_code_assistant.config import CopilotSettings, load_settings, write_settings

    settings = Settings(agents=[
        AgentConfig(name="copilot", runtime="docker"),
        AgentConfig(name="claude", runtime="host", executable="claude", timeout=120, max_timeout=180),
    ])
    target = tmp_path / "agents.toml"
    write_settings(target, settings)
    again = load_settings(target, env={})
    assert [
        (agent.name, agent.execution_settings(again.copilot)) for agent in again.agents
    ] == [
        (agent.name, agent.execution_settings(settings.copilot)) for agent in settings.agents
    ]
    assert again.agents[0].execution_settings(CopilotSettings()).image == "rca-copilot:latest"
    assert again.agents[1].execution_settings(CopilotSettings()).executable == "claude"


def test_legacy_agent_timeout_above_3600_remains_supported():
    from remote_code_assistant.config import CopilotSettings

    settings = Settings(copilot=CopilotSettings(enabled=True, timeout=4000, max_timeout=5000))
    assert settings.agents[0].timeout == 4000


def test_writing_agents_preserves_inherited_legacy_runtime(tmp_path):
    from remote_code_assistant.config import CopilotSettings, load_settings, write_settings

    settings = Settings(
        copilot=CopilotSettings(runtime="host"),
        agents=[AgentConfig(name="claude", executable="claude")],
    )
    target = tmp_path / "inherited.toml"
    write_settings(target, settings)
    again = load_settings(target, env={})
    [claude] = [agent for agent in again.agents if agent.name == "claude"]
    assert claude.execution_settings(again.copilot).runtime == "host"


def test_legacy_host_agent_cannot_bypass_concurrency_with_disabled_agents():
    with pytest.raises(ValidationError, match="requires copilot.runtime"):
        Settings(
            copilot={"enabled": True, "runtime": "host"},
            agents=[AgentConfig(name="gemini", enabled=False)],
            execution={"max_concurrent_jobs": 2},
        )
