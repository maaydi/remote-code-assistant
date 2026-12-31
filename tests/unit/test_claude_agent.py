"""Unit tests for the built-in Claude Code adapter and v6.0 multi-agent config."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from remote_code_assistant.config import AgentConfig, Settings, load_settings, write_settings
from remote_code_assistant.config.models import DEFAULT_CLAUDE_TOOLS
from remote_code_assistant.domain.enums import FusionTier
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.server.agents import (
    _FACTORIES,
    ClaudeAgent,
    CopilotAgent,
    create_agent_instance,
    missing_token_message,
    resolve_agent_token,
)
from remote_code_assistant.server.runtime import ExecutionRuntime

CLAUDE_HELP = (
    "--print --no-session-persistence --permission-prompts "
    "--allowedTools --dangerously-skip-permissions --model"
)


class StubRuntime(ExecutionRuntime):
    def __init__(self, *, version="2.1.334 (Claude Code)", help_text=CLAUDE_HELP, error=None, requires_token=True):
        self.version = version
        self.help_text = help_text
        self.error = error
        self._requires_token = requires_token
        self.inspections = 0

    @property
    def requires_token(self):
        return self._requires_token

    def inspect(self):
        self.inspections += 1
        if self.error is not None:
            raise self.error
        return self.version, self.help_text

    def start(self, job_id, arguments, token, stop):
        raise AssertionError("not executed")

    def cancel(self, job_id):
        pass

    def finish(self, job_id):
        return []


def test_claude_factory_is_registered_by_default():
    assert _FACTORIES.get("claude") is ClaudeAgent
    assert _FACTORIES.get("copilot") is CopilotAgent


def test_claude_agent_config_defaults_and_round_trip(tmp_path):
    cfg = AgentConfig(name="claude")
    assert cfg.executable == "claude"
    assert cfg.allowed_tools == DEFAULT_CLAUDE_TOOLS
    execution = cfg.execution_settings()
    assert execution.runtime == "docker"
    assert execution.image == "rca-claude:latest"
    assert execution.executable == "claude"

    custom = AgentConfig(name="claude", runtime="docker", executable="my-claude", allowed_tools="Read,Edit")
    target = tmp_path / "server.toml"
    write_settings(target, Settings(agents=[custom]))
    loaded = load_settings(target, env={})
    assert loaded.agents[0].executable == "my-claude"
    assert loaded.agents[0].allowed_tools == "Read,Edit"


def test_enabled_agents_and_default_agent_config_resolution(tmp_path):
    toml = tmp_path / "server.toml"
    toml.write_text(
        '[execution]\ndefault_agent = "claude"\nenabled_agents = "copilot, claude"\n'
        '[agents.copilot]\nruntime = "docker"\n',
        encoding="utf-8",
    )
    settings = load_settings(toml, env={})
    assert settings.execution.enabled_agents == "copilot,claude"
    assert settings.execution.default_agent == "claude"
    by_name = {agent.name: agent for agent in settings.agents}
    assert by_name["copilot"].enabled is True
    assert by_name["claude"].enabled is True
    assert by_name["claude"].execution_settings().image == "rca-claude:latest"


def test_enabled_agents_disables_unlisted_tables_and_supports_env(tmp_path):
    toml = tmp_path / "server.toml"
    toml.write_text(
        '[agents.copilot]\nenabled = true\n[agents.claude]\nruntime = "docker"\n',
        encoding="utf-8",
    )
    settings = load_settings(
        toml,
        env={"RCA_EXECUTION_ENABLED_AGENTS": "claude", "RCA_EXECUTION_DEFAULT_AGENT": "claude"},
    )
    by_name = {agent.name: agent for agent in settings.agents}
    assert by_name["copilot"].enabled is False
    assert by_name["claude"].enabled is True
    assert settings.execution.default_agent == "claude"


def test_writing_settings_does_not_turn_an_unlisted_agent_into_an_explicitly_disabled_one(tmp_path):
    source, written = tmp_path / "source.toml", tmp_path / "written.toml"
    source.write_text(
        '[execution]\nenabled_agents = "claude"\n[agents.copilot]\nruntime = "docker"\n'
        '[agents.codex]\nenabled = false\n',
        encoding="utf-8",
    )
    write_settings(written, load_settings(source, env={}))
    unchanged = load_settings(written, env={})
    assert {a.name: a.enabled for a in unchanged.agents} == {"copilot": False, "codex": False, "claude": True}
    env = {"RCA_EXECUTION_ENABLED_AGENTS": "copilot,claude,codex", "RCA_EXECUTION_DEFAULT_AGENT": "copilot"}
    listed = load_settings(written, env=env)
    assert {a.name: a.enabled for a in listed.agents} == {"copilot": True, "codex": False, "claude": True}


def test_explicitly_disabled_agent_stays_disabled_and_cannot_be_default(tmp_path):
    toml = tmp_path / "server.toml"
    toml.write_text('[agents.claude]\nenabled = false\n', encoding="utf-8")
    env = {"RCA_EXECUTION_ENABLED_AGENTS": "copilot,claude"}
    settings = load_settings(toml, env=env)
    assert {agent.name: agent.enabled for agent in settings.agents} == {"copilot": True, "claude": False}
    with pytest.raises(ConfigurationError, match="default_agent 'claude' must be an enabled agent"):
        load_settings(toml, env={**env, "RCA_EXECUTION_DEFAULT_AGENT": "claude"})


@pytest.mark.parametrize("value", ["", "   "])
def test_blank_enabled_agents_environment_is_rejected(tmp_path, value):
    toml = tmp_path / "server.toml"
    toml.write_text("[agents.claude]\nenabled = true\n", encoding="utf-8")
    with pytest.raises(ConfigurationError, match=r"execution\.enabled_agents must be a comma-separated list"):
        load_settings(toml, env={"RCA_EXECUTION_ENABLED_AGENTS": value})


def test_shorthand_docker_agent_satisfies_host_isolation_policy():
    settings = Settings(execution={"enabled_agents": "copilot,claude"}, agents={"claude": {"runtime": "host"}})
    assert {agent.name: agent.execution_settings().runtime for agent in settings.agents} == {
        "copilot": "docker", "claude": "host",
    }
    with pytest.raises(ConfigurationError, match="requires at least one docker-runtime agent"):
        Settings(
            execution={"enabled_agents": "copilot,claude"},
            agents={"claude": {"runtime": "host"}, "copilot": {"enabled": False}},
        )


@pytest.mark.parametrize("kwargs", [
    {"default_agent": "claude"},
    {"enabled_agents": "copilot", "default_agent": "claude"},
    {"enabled_agents": ""},
    {"enabled_agents": "  "},
    {"enabled_agents": "copilot,,claude"},
    {"enabled_agents": "Copilot"},
])
def test_invalid_execution_agent_options_rejected(kwargs):
    with pytest.raises(ValidationError):
        Settings(execution=kwargs)


def test_claude_probe_and_missing_flags():
    runtime = StubRuntime()
    agent = ClaudeAgent(runtime, AgentConfig(name="claude").execution_settings())
    status = agent.is_available()
    assert status.available and status.version == "2.1.334 (Claude Code)"
    assert agent.is_available() is status
    assert runtime.inspections == 1

    agent.invalidate_availability_cache()
    runtime.help_text = "--print --allowedTools"
    missing = agent.is_available()
    assert not missing.available
    assert missing.missing_flags == ["--no-session-persistence", "--permission-prompts"]

    agent.invalidate_availability_cache()
    runtime.error = ConfigurationError("no claude")
    failed = agent.is_available()
    assert not failed.available and failed.reason == "no claude"


def test_claude_prepare_arguments_standard_allow_all_model_and_dash_prompt():
    runtime = StubRuntime()
    cfg = AgentConfig(name="claude", allowed_tools="Read,Edit,Bash(git *)").execution_settings()
    agent = ClaudeAgent(runtime, cfg)

    version, args = agent.prepare_arguments("-fix this bug", "sonnet")
    assert version == "2.1.334 (Claude Code)"
    assert args == [
        "--print",
        "--no-session-persistence",
        "--permission-prompts=none",
        "--allowedTools",
        "Read,Edit,Bash(git *)",
        "--model",
        "sonnet",
        "--",
        "-fix this bug",
    ]

    _, allow_all_args = agent.prepare_arguments("refactor", None, allow_all=True)
    assert "--dangerously-skip-permissions" in allow_all_args
    assert "--allowedTools" not in allow_all_args
    assert allow_all_args[-2:] == ["--", "refactor"]

    all_cfg = AgentConfig(name="claude", allowed_tools="all").execution_settings()
    _, cfg_all_args = ClaudeAgent(runtime, all_cfg).prepare_arguments("refactor", None)
    assert "--dangerously-skip-permissions" in cfg_all_args


def test_claude_prepare_arguments_rejects_fusion_tier_empty_tools_and_missing_flags():
    runtime = StubRuntime()
    agent = ClaudeAgent(runtime, AgentConfig(name="claude").execution_settings())
    with pytest.raises(ConfigurationError, match="--fusion-tier"):
        agent.prepare_arguments("task", "fusion", fusion_tier=FusionTier.HIGH)

    empty_tools = ClaudeAgent(runtime, AgentConfig(name="claude", allowed_tools=" , ").execution_settings())
    with pytest.raises(ConfigurationError, match="allowlist is empty"):
        empty_tools.prepare_arguments("task", None)

    missing_flag_agent = ClaudeAgent(
        StubRuntime(help_text="--print --no-session-persistence --permission-prompts --allowedTools"),
        AgentConfig(name="claude").execution_settings(),
    )
    with pytest.raises(ConfigurationError, match="--dangerously-skip-permissions"):
        missing_flag_agent.prepare_arguments("task", None, allow_all=True)


def test_create_agent_instance_preserves_host_runtime():
    runtime = StubRuntime(requires_token=False)
    cfg = AgentConfig(name="claude", runtime="host")
    instance = create_agent_instance(cfg, runtime)
    assert isinstance(instance, ClaudeAgent)
    assert instance.runtime_name == "host"
    assert instance.settings.executable == "claude"


def test_provider_token_resolution_and_messages():
    assert resolve_agent_token("claude", env={"ANTHROPIC_API_KEY": "ak", "CLAUDE_CODE_OAUTH_TOKEN": "ok"}) == (
        "ak", "ANTHROPIC_API_KEY",
    )
    assert resolve_agent_token("claude", env={"CLAUDE_CODE_OAUTH_TOKEN": "ok"}) == (
        "ok", "CLAUDE_CODE_OAUTH_TOKEN",
    )
    assert resolve_agent_token("claude", env={}) == (None, "ANTHROPIC_API_KEY")
    assert "ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN" in missing_token_message("claude")
    assert resolve_agent_token("copilot", env={"COPILOT_GITHUB_TOKEN": "ghp"}) == ("ghp", "COPILOT_GITHUB_TOKEN")
    assert resolve_agent_token("copilot", runtime="host", env={"GH_TOKEN": "gh"}) == ("gh", "GH_TOKEN")
