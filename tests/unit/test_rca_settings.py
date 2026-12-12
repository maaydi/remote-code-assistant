import pytest
from conftest import TOKEN
from typer.testing import CliRunner

from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings
from remote_code_assistant.config.models import ClientSettings
from remote_code_assistant.domain.exceptions import ConfigurationError

runner = CliRunner()


def test_init_round_trip_and_masked_configuration(tmp_path):
    result = runner.invoke(app, ["init", "--local", "--token", TOKEN])
    assert result.exit_code == 0, result.output
    path = tmp_path / "remote-code-assistant.toml"
    settings = load_settings(path, env={})
    assert settings.token == TOKEN
    assert settings.client.server_url is None
    assert "[server]" in path.read_text()
    assert "[client]" in path.read_text()
    shown = runner.invoke(app, ["config"])
    assert shown.exit_code == 0 and TOKEN not in shown.output
    again = runner.invoke(app, ["init", "--local"])
    assert again.exit_code == 2 and "already exists" in again.output


def test_legacy_environment_is_ignored_and_current_cli_overrides_environment(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[client]\nserver_url = "http://file"\n[security]\ntoken = "file-token"\n')
    env = {
        "GIT_SYNC_TOKEN": "legacy-token",
        "GIT_SYNC_PRODUCER_URL": "http://legacy",
        "RCA_SECURITY_TOKEN": TOKEN,
        "RCA_CLIENT_SERVER_URL": "http://new",
    }
    settings = load_settings(path, env=env)
    assert settings.token == TOKEN and settings.client.server_url == "http://new"
    settings = load_settings(path, {"client": {"server_url": "http://cli"}}, env)
    assert settings.client.server_url == "http://cli"


def test_host_runtime_configuration_is_opt_in_and_supports_overrides(tmp_path):
    assert load_settings(env={}).agents == []
    config = tmp_path / "host.toml"
    config.write_text(
        '[agents.copilot]\nenabled = true\nruntime = "host"\nexecutable = "custom-copilot"\n\n'
        '[agents.isolated]\nenabled = true\nruntime = "docker"\n'
    )
    settings = load_settings(config, env={})
    copilot = next(agent for agent in settings.agents if agent.name == "copilot")
    assert copilot.runtime == "host"
    assert copilot.executable == "custom-copilot"
    assert next(agent for agent in load_settings(config, env={"RCA_COPILOT_RUNTIME": "docker"}).agents
                if agent.name == "copilot").runtime == "host"
    overridden = load_settings(config, {"agents": {"copilot": {"runtime": "docker"}}}, env={})
    assert next(agent for agent in overridden.agents if agent.name == "copilot").runtime == "docker"


def test_legacy_configuration_filename_is_not_discovered(tmp_path):
    path = tmp_path / "git-sync.toml"
    path.write_text(f'[consumer]\nproducer_url = "http://legacy"\n[security]\ntoken = "{TOKEN}"\n')
    before = path.read_bytes()
    settings = load_settings(env={})
    assert settings.client.server_url is None and settings.token is None
    assert settings.config_file is None
    assert path.read_bytes() == before


@pytest.mark.parametrize("content", ['[unknown]\nx = 1', 'client = "invalid"', '[client]\ntimeout = -1'])
def test_invalid_configuration_reports_configuration_error(tmp_path, content):
    path = tmp_path / "config.toml"
    path.write_text(content)
    with pytest.raises(ConfigurationError):
        load_settings(path, env={})


def test_client_verify_is_the_ca_bundle_when_given_else_the_flag(tmp_path):
    bundle = tmp_path / "ca.pem"
    assert ClientSettings().verify is True
    assert ClientSettings(verify_tls=False).verify is False
    assert ClientSettings(ca_cert=bundle).verify == str(bundle)
    assert ClientSettings(ca_cert=bundle, verify_tls=False).verify == str(bundle)
