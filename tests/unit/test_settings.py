"""Layered configuration and rejection of removed configuration inputs."""

from pathlib import Path

import pytest
from conftest import TOKEN
from typer.testing import CliRunner

from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings, write_settings
from remote_code_assistant.domain.exceptions import ConfigurationError

runner = CliRunner()


def _write_current_config(path: Path) -> Path:
    path.write_text(
        '[server]\nhost = "0.0.0.0"\nport = 9000\n\n'
        '[client]\nserver_url = "http://file:1"\n\n'
        '[security]\ntoken = "from-file-token-123456"\n',
        encoding="utf-8",
    )
    return path


# ------------------------------------------------------------- current names
def test_precedence_cli_over_env_over_file_over_defaults(tmp_path):
    config = _write_current_config(tmp_path / "c.toml")
    env = {"RCA_SERVER_PORT": "9100", "RCA_TOKEN": "from-env-token-1234567"}
    settings = load_settings(config, {"server": {"port": 9200, "host": None}}, env=env)
    assert settings.server.port == 9200  # command line
    assert settings.token == "from-env-token-1234567"  # environment beats file
    assert settings.server.host == "0.0.0.0"  # file (a None override is ignored)
    assert settings.client.timeout == 120.0  # default
    assert settings.config_file == config


def test_current_names_produce_no_deprecation_notice(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_current_config(tmp_path / "remote-code-assistant.toml")
    settings = load_settings(env={"RCA_CLIENT_TIMEOUT": "30", "RCA_CONFIG": ""})
    assert settings.client.timeout == 30


def test_invalid_configuration_is_reported(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[server]\nprot = 1\n", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_settings(bad, env={})
    with pytest.raises(ConfigurationError):
        load_settings(tmp_path / "missing.toml", env={})
    with pytest.raises(ConfigurationError):
        load_settings(None, {"server": {"port": 70000}}, env={})


def test_prompt_templates_load_from_client_configuration(tmp_path):
    path = tmp_path / "prompts.toml"
    path.write_text('[prompts]\nimplement = "Implement task {task}."\n', encoding="utf-8")

    settings = load_settings(path, env={})

    assert settings.prompts == {"implement": "Implement task {task}."}


def test_invalid_prompt_template_placeholders_are_rejected(tmp_path):
    path = tmp_path / "prompts.toml"
    path.write_text('[prompts]\nimplement = "Implement {task!r}."\n', encoding="utf-8")

    with pytest.raises(ConfigurationError, match="only plain"):
        load_settings(path, env={})


def test_write_settings_round_trips_windows_paths_and_quotes(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    settings = load_settings(env={}, overrides={
        "client": {"projects_root": r"C:\dev\my projects", "server_url": "http://h:1"},
        "security": {"token": 'quote"token-1234567890'},
    })
    write_settings(path, settings)
    again = load_settings(path, env={})
    assert str(again.client.projects_root) == str(Path(r"C:\dev\my projects"))
    assert again.client.server_url == "http://h:1"
    assert again.token == 'quote"token-1234567890'


@pytest.mark.parametrize("content", [
    '[producer]\nport = 9000\n',
    '[consumer]\nproducer_url = "http://legacy"\n',
    '[client]\nproducer_url = "http://legacy"\n',
    '[copilot]\nenabled = true\n',
])
def test_removed_configuration_sections_and_keys_are_rejected(tmp_path, content):
    path = tmp_path / "legacy.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationError, match="invalid configuration"):
        load_settings(path, env={})


def test_legacy_environment_variables_are_ignored():
    settings = load_settings(env={
        "GIT_SYNC_PRODUCER_PORT": "9100",
        "GIT_SYNC_TOKEN": "legacy-token-12345678",
        "GIT_SYNC_PRODUCER_URL": "http://legacy",
        "RCA_COPILOT_RUNTIME": "host",
    })
    assert settings.server.port == 8765
    assert settings.token is None and settings.client.server_url is None
    assert settings.agents == []


def test_legacy_config_filename_and_environment_are_not_discovered(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = _write_current_config(tmp_path / "git-sync.toml")
    settings = load_settings(env={"GIT_SYNC_CONFIG": str(old)})
    assert settings.config_file is None
    assert settings.server.port == 8765


def test_cli_does_not_warn_for_ignored_legacy_environment():
    result = runner.invoke(app, ["init", "--local", "--token", TOKEN], env={"GIT_SYNC_PRODUCER_PORT": "9100"})
    assert result.exit_code == 0, result.output
    assert "deprecated" not in result.output.lower()
    assert "Warning:" not in result.output


def test_cli_is_silent_without_legacy_inputs():
    result = runner.invoke(app, ["config"])
    assert result.exit_code == 0 and "deprecated" not in result.output
