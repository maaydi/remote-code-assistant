from pathlib import Path

import pytest

from git_sync.config.settings import load_settings, update_config_file
from git_sync.domain.exceptions import ConfigurationError


def _write_config(path: Path) -> Path:
    path.write_text(
        '[producer]\nhost = "0.0.0.0"\nport = 9000\n\n'
        '[consumer]\nproducer_url = "http://file:1"\n\n'
        '[security]\ntoken = "from-file-token-123456"\n',
        encoding="utf-8",
    )
    return path


def test_precedence_cli_over_env_over_file_over_defaults(tmp_path):
    config = _write_config(tmp_path / "c.toml")
    env = {"GIT_SYNC_PRODUCER_PORT": "9100", "GIT_SYNC_TOKEN": "from-env-token-1234567"}
    settings = load_settings(config, {"producer": {"port": 9200, "host": None}}, env=env)
    assert settings.producer.port == 9200  # CLI
    assert settings.token == "from-env-token-1234567"  # env beats file
    assert settings.producer.host == "0.0.0.0"  # file (CLI None ignored)
    assert settings.consumer.timeout == 120.0  # default
    assert settings.config_file == config


def test_discovers_local_config_and_env_path(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _write_config(tmp_path / "git-sync.toml")
    assert load_settings(env={}).producer.port == 9000
    other = _write_config(tmp_path / "other.toml")
    assert load_settings(env={"GIT_SYNC_CONFIG": str(other)}).config_file == other


def test_invalid_configuration_is_reported(tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[producer]\nprot = 1\n", encoding="utf-8")
    with pytest.raises(ConfigurationError):
        load_settings(bad, env={})
    with pytest.raises(ConfigurationError):
        load_settings(tmp_path / "missing.toml", env={})
    with pytest.raises(ConfigurationError):
        load_settings(None, {"producer": {"port": 70000}}, env={})


def test_update_config_file_round_trips_windows_paths(tmp_path):
    path = tmp_path / "cfg" / "config.toml"
    update_config_file(path, {"consumer": {"project": r"C:\dev\my app", "producer_url": "http://h:1"}})
    update_config_file(path, {"security": {"token": 'quote"token-1234567890'}})
    settings = load_settings(path, env={})
    assert str(settings.consumer.project) == str(Path(r"C:\dev\my app"))
    assert settings.consumer.producer_url == "http://h:1"
    assert settings.token == 'quote"token-1234567890'
