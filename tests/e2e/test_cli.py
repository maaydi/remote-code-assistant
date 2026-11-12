"""End-to-end tests: real uvicorn producer on a loopback port + the Typer CLI."""

import socket
import threading
import time

import pytest
import uvicorn
from typer.testing import CliRunner

from conftest import TOKEN, make_service, tree_snapshot, write
from git_sync.cli.main import app
from git_sync.config.settings import load_settings, user_config_path
from git_sync.producer.server import create_app

runner = CliRunner()


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def live_producer(repo_pair):
    producer, consumer = repo_pair
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(
        create_app(make_service(producer), TOKEN), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        if time.monotonic() > deadline:
            raise RuntimeError("producer did not start")
        time.sleep(0.05)
    yield producer, consumer, f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


def _args(consumer, url, *extra):
    return [*extra, "--project", str(consumer), "--producer", url, "--token", TOKEN]


def _changes(producer):
    write(producer, "src/services/user_service.py", "def user():\n    return 42\n")
    write(producer, "src/utils/validation.py", "VALID = True\n")
    (producer / "src/legacy/old_service.py").unlink()
    from conftest import git
    git(producer, "mv", "src/api/old_route.py", "src/api/new_route.py")


def test_status_lists_pending_changes(live_producer):
    producer, consumer, url = live_producer
    _changes(producer)
    result = runner.invoke(app, ["status", "--producer", url, "--token", TOKEN])
    assert result.exit_code == 0, result.output
    assert "M  src/services/user_service.py" in result.output
    assert "R  src/api/old_route.py -> src/api/new_route.py" in result.output
    assert "Total: 4 files" in result.output


def test_dry_run_and_declined_confirmation_change_nothing(live_producer):
    producer, consumer, url = live_producer
    _changes(producer)
    before = tree_snapshot(consumer)

    dry = runner.invoke(app, _args(consumer, url, "pull", "--dry-run"))
    assert dry.exit_code == 0, dry.output
    assert "Dry run: no files were changed." in dry.output

    declined = runner.invoke(app, _args(consumer, url, "pull"), input="n\n")
    assert declined.exit_code == 1
    assert "Apply these changes? [y/N]" in declined.output
    assert tree_snapshot(consumer) == before


def test_pull_applies_changes_after_confirmation(live_producer):
    producer, consumer, url = live_producer
    _changes(producer)
    result = runner.invoke(app, _args(consumer, url, "pull"), input="y\n")
    assert result.exit_code == 0, result.output
    for expected in ("Changes available from producer:", "D  src/legacy/old_service.py",
                     "Successfully synchronized 4 files.", "Modified: 1", "Added:    1",
                     "Deleted:  1", "Renamed:  1", "ready for review"):
        assert expected in result.output
    assert tree_snapshot(consumer) == tree_snapshot(producer)


def test_conflicts_exit_with_code_3_and_force_overrides(live_producer):
    producer, consumer, url = live_producer
    _changes(producer)
    write(consumer, "src/services/user_service.py", "mine\n")

    blocked = runner.invoke(app, _args(consumer, url, "pull", "-y"))
    assert blocked.exit_code == 3
    assert "CONFLICT" in blocked.output and "Nothing was applied" in blocked.output
    assert (consumer / "src/services/user_service.py").read_text() == "mine\n"

    forced = runner.invoke(app, _args(consumer, url, "pull", "-y", "--force"))
    assert forced.exit_code == 0, forced.output
    assert "OVERWRITE" in forced.output and "Backup of replaced files" in forced.output
    assert tree_snapshot(consumer) == tree_snapshot(producer)


def test_consumer_connect_persists_settings_for_plain_pull(live_producer):
    producer, consumer, url = live_producer
    _changes(producer)
    connect = runner.invoke(app, ["consumer", "--project", str(consumer), "--producer", url, "--token", TOKEN])
    assert connect.exit_code == 0, connect.output
    assert "Pending changes on producer: 4" in connect.output
    saved = load_settings(user_config_path())
    assert saved.consumer.producer_url == url and saved.token == TOKEN

    pulled = runner.invoke(app, ["pull", "--yes"])
    assert pulled.exit_code == 0, pulled.output
    assert tree_snapshot(consumer) == tree_snapshot(producer)


def test_consumer_pull_subcommand_form(live_producer):
    producer, consumer, url = live_producer
    _changes(producer)
    result = runner.invoke(app, ["consumer", *_args(consumer, url), "pull", "-y"])
    assert result.exit_code == 0, result.output
    assert tree_snapshot(consumer) == tree_snapshot(producer)


def test_wrong_token_and_unavailable_producer_exit_with_code_4(live_producer):
    _, consumer, url = live_producer
    bad = runner.invoke(app, ["status", "--producer", url, "--token", "wrong-token-1234567890"])
    assert bad.exit_code == 4 and "rejected the token" in bad.output
    down = runner.invoke(app, ["status", "--producer", f"http://127.0.0.1:{_free_port()}", "--token", TOKEN])
    assert down.exit_code == 4 and "cannot reach producer" in down.output


def test_init_and_config_show_mask_token(tmp_path):
    result = runner.invoke(app, ["init", "--local", "--producer-url", "http://10.0.0.5:8765"])
    assert result.exit_code == 0, result.output
    token = load_settings(tmp_path / "git-sync.toml").token
    assert token and len(token) >= 32

    shown = runner.invoke(app, ["config", "show"])
    assert shown.exit_code == 0
    assert 'producer_url = "http://10.0.0.5:8765"' in shown.output
    assert token not in shown.output

    again = runner.invoke(app, ["init", "--local"])
    assert again.exit_code == 2 and "already exists" in again.output


def test_missing_producer_url_is_a_configuration_error(repo_pair):
    _, consumer = repo_pair
    result = runner.invoke(app, ["pull", "--project", str(consumer)])
    assert result.exit_code == 2 and "producer URL is not configured" in result.output
