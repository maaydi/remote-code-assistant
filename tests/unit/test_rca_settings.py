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


def test_new_environment_overrides_legacy_and_cli_overrides_both(tmp_path):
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
    assert load_settings(env={}).copilot.runtime == "docker"
    config = tmp_path / "host.toml"
    config.write_text('[copilot]\nruntime = "host"\nexecutable = "custom-copilot"\n')
    settings = load_settings(config, env={})
    assert settings.copilot.runtime == "host"
    assert settings.copilot.executable == "custom-copilot"
    assert load_settings(config, env={"RCA_COPILOT_RUNTIME": "docker"}).copilot.runtime == "docker"
    assert load_settings(config, {"copilot": {"runtime": "host"}}, {"RCA_COPILOT_RUNTIME": "docker"}).copilot.runtime == "host"
    with pytest.raises(ConfigurationError, match="invalid configuration"):
        load_settings(config, env={"RCA_COPILOT_RUNTIME": "invalid"})


def test_legacy_configuration_is_discovered_without_rewriting(tmp_path):
    path = tmp_path / "git-sync.toml"
    path.write_text(f'[consumer]\nproducer_url = "http://legacy"\n[security]\ntoken = "{TOKEN}"\n')
    before = path.read_bytes()
    settings = load_settings(env={})
    assert settings.client.server_url == "http://legacy" and settings.token == TOKEN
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
