"""Layered configuration, including the legacy ``git-sync`` inputs that still work (and warn) in 3.x."""

from pathlib import Path

import pytest
from conftest import TOKEN
from typer.testing import CliRunner

from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings, write_settings
from remote_code_assistant.config.legacy import user_config_path as legacy_user_config_path
from remote_code_assistant.domain.exceptions import ConfigurationError

runner = CliRunner()
SUFFIX = "is deprecated and will stop working in 4.0; use"


def _write_current_config(path: Path) -> Path:
    path.write_text(
        '[server]\nhost = "0.0.0.0"\nport = 9000\n\n'
        '[client]\nserver_url = "http://file:1"\n\n'
        '[security]\ntoken = "from-file-token-123456"\n',
        encoding="utf-8",
    )
    return path


def _write_legacy_config(path: Path) -> Path:
    path.write_text(
        '[producer]\nhost = "0.0.0.0"\nport = 9000\n\n'
        '[consumer]\nproducer_url = "http://file:1"\n\n'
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
    assert settings.deprecations == []


def test_current_names_produce_no_deprecation_notice(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_current_config(tmp_path / "remote-code-assistant.toml")
    settings = load_settings(env={"RCA_CLIENT_TIMEOUT": "30", "RCA_CONFIG": ""})
    assert settings.client.timeout == 30 and settings.deprecations == []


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
        "client": {"project": r"C:\dev\my app", "server_url": "http://h:1"},
        "security": {"token": 'quote"token-1234567890'},
    })
    write_settings(path, settings)
    again = load_settings(path, env={})
    assert str(again.client.project) == str(Path(r"C:\dev\my app"))
    assert again.client.server_url == "http://h:1"
    assert again.token == 'quote"token-1234567890'


# ----------------------------------------------------------- legacy: contents
def test_legacy_sections_and_keys_load_and_name_their_replacement(tmp_path):
    path = _write_legacy_config(tmp_path / "old.toml")
    settings = load_settings(path, env={})
    assert settings.server.port == 9000 and settings.server.host == "0.0.0.0"
    assert settings.client.server_url == "http://file:1"
    assert settings.token == "from-file-token-123456"
    assert settings.deprecations == [
        f"[producer] in {path} {SUFFIX} [server]",
        f"[consumer] in {path} {SUFFIX} [client]",
        f"client.producer_url in {path} {SUFFIX} client.server_url",
    ]


def test_legacy_environment_loads_and_names_its_replacement(tmp_path):
    path = _write_current_config(tmp_path / "c.toml")
    env = {
        "GIT_SYNC_PRODUCER_PORT": "9100",
        "GIT_SYNC_TOKEN": "from-env-token-1234567",
        "GIT_SYNC_CONSUMER_TIMEOUT": "30",
        "GIT_SYNC_PRODUCER_URL": "http://env:2",
    }
    settings = load_settings(path, env=env)
    assert settings.server.port == 9100
    assert settings.token == "from-env-token-1234567"  # legacy environment still beats the file
    assert settings.client.timeout == 30
    assert settings.client.server_url == "http://env:2"
    assert settings.deprecations == [
        f"GIT_SYNC_PRODUCER_PORT {SUFFIX} RCA_SERVER_PORT",
        f"GIT_SYNC_CONSUMER_TIMEOUT {SUFFIX} RCA_CLIENT_TIMEOUT",
        f"GIT_SYNC_TOKEN {SUFFIX} RCA_TOKEN",
        f"GIT_SYNC_PRODUCER_URL {SUFFIX} RCA_SERVER_URL",
    ]


def test_current_environment_beats_legacy_environment():
    env = {"GIT_SYNC_PRODUCER_URL": "http://legacy", "RCA_SERVER_URL": "http://new", "GIT_SYNC_TOKEN": "legacy-token-12345678"}
    settings = load_settings(env=env)
    assert settings.client.server_url == "http://new" and settings.token == "legacy-token-12345678"
    assert len(settings.deprecations) == 2  # both legacy variables were read, so both are reported


@pytest.mark.parametrize("content,message", [
    ('[producer]\nport = 1\n[server]\nport = 2\n', "cannot combine [producer] and [server]"),
    ('[client]\nserver_url = "http://a"\nproducer_url = "http://b"\n', "cannot combine client.server_url and client.producer_url"),
])
def test_mixing_legacy_and_current_names_is_rejected(tmp_path, content, message):
    path = tmp_path / "mixed.toml"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(ConfigurationError, match=message.replace("[", r"\[").replace(".", r"\.")):
        load_settings(path, env={})


# --------------------------------------------------------- legacy: locations
def test_legacy_local_file_name_is_discovered_and_reported(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    old = _write_current_config(tmp_path / "git-sync.toml")
    settings = load_settings(env={})
    assert settings.config_file == old and settings.server.port == 9000
    assert settings.deprecations == [f"configuration file {old} {SUFFIX} {tmp_path / 'remote-code-assistant.toml'}"]


def test_legacy_user_file_location_is_discovered_and_reported():
    old = legacy_user_config_path()
    old.parent.mkdir(parents=True)
    _write_current_config(old)
    settings = load_settings(env={})
    assert settings.config_file == old
    assert len(settings.deprecations) == 1 and str(old) in settings.deprecations[0]


def test_current_file_wins_over_legacy_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_current_config(tmp_path / "git-sync.toml")
    current = tmp_path / "remote-code-assistant.toml"
    current.write_text("[server]\nport = 9555\n", encoding="utf-8")
    settings = load_settings(env={})
    assert settings.config_file == current and settings.server.port == 9555 and settings.deprecations == []


def test_git_sync_config_variable_is_honoured_and_reported(tmp_path):
    other = _write_current_config(tmp_path / "other.toml")
    settings = load_settings(env={"GIT_SYNC_CONFIG": str(other)})
    assert settings.config_file == other
    assert settings.deprecations == [f"GIT_SYNC_CONFIG {SUFFIX} RCA_CONFIG"]
    with pytest.raises(ConfigurationError, match="GIT_SYNC_CONFIG points to a missing file"):
        load_settings(env={"GIT_SYNC_CONFIG": str(tmp_path / "missing.toml")})


# ------------------------------------------------------------ what users see
def test_cli_prints_each_legacy_notice_once_on_stderr():
    result = runner.invoke(app, ["init", "--local", "--token", TOKEN], env={"GIT_SYNC_PRODUCER_PORT": "9100"})
    assert result.exit_code == 0, result.output
    # `init` loads the configuration twice; the notice must still appear only once.
    assert result.output.count(f"GIT_SYNC_PRODUCER_PORT {SUFFIX} RCA_SERVER_PORT") == 1
    assert "Warning:" in result.output


def test_cli_is_silent_without_legacy_inputs():
    result = runner.invoke(app, ["config"])
    assert result.exit_code == 0 and "deprecated" not in result.output
