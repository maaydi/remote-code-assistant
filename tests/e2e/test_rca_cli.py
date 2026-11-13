import socket
import threading
import time

import pytest
import uvicorn
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from conftest import TOKEN, git, make_service, tree_snapshot, write
from remote_code_assistant.cli import app
from remote_code_assistant.server.api import create_app

runner = CliRunner()


@pytest.fixture
def live_rca(repo_pair):
    remote, local = repo_pair
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(
        create_app(make_service(remote), TOKEN), host="127.0.0.1", port=port, log_level="warning",
    ))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("RCA server did not start")
            time.sleep(0.05)
        yield remote, local, f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


def _options(local, url):
    return ["--server", url, "--project", str(local), "--token", TOKEN]


def _changes(remote):
    write(remote, "README.md", "updated\n")
    write(remote, "new.bin", bytes(range(256)))
    (remote / "src/legacy/old_service.py").unlink()
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")


def test_shell_preview_decline_and_recover_from_unknown_command(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    before = tree_snapshot(local)
    result = runner.invoke(app, _options(local, url), input=(
        "/help\n/projects\n/cd my-app\n/status\n/fetch --dry-run\n"
        "/fetch\nn\n/copilot\n/help fetch\n/exit\n"
    ))
    assert result.exit_code == 0, result.output
    assert "my-app >" in result.output
    assert "Dry run: no files were changed." in result.output
    assert "Aborted. No files were changed." in result.output
    assert "unknown command '/copilot'" in result.output
    assert "Example: /fetch --dry-run" in result.output
    assert tree_snapshot(local) == before


def test_shell_blocks_conflicts_then_force_applies_git_changes(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    write(local, "README.md", "local edit\n")
    index = (local / ".git" / "index").read_bytes()
    head = git(local, "rev-parse", "HEAD")
    result = runner.invoke(app, _options(local, url), input=(
        "/cd my-app\n/fetch --yes\n/fetch --force\ny\n/exit\n"
    ))
    assert result.exit_code == 0, result.output
    assert "Nothing was applied" in result.output
    assert "Backup of replaced files" in result.output
    assert tree_snapshot(local) == tree_snapshot(remote)
    assert git(local, "rev-parse", "HEAD") == head
    assert (local / ".git" / "index").read_bytes() == index


def test_scriptable_fetch_uses_same_dry_run_and_apply_flow(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    before = tree_snapshot(local)
    options = _options(local, url)
    dry = runner.invoke(app, [*options, "fetch", "my-app", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert tree_snapshot(local) == before
    applied = runner.invoke(app, [*options, "fetch", "my-app", "--yes"])
    assert applied.exit_code == 0, applied.output
    assert tree_snapshot(local) == tree_snapshot(remote)


def test_shell_ctrl_c_does_not_end_session_and_eof_exits(live_rca, monkeypatch):
    _, local, url = live_rca
    lines = iter([KeyboardInterrupt(), "/help", EOFError()])
    prompts = []

    def read(prompt):
        prompts.append(prompt)
        value = next(lines)
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr("builtins.input", read)
    result = runner.invoke(app, _options(local, url))
    assert result.exit_code == 0, result.output
    assert len(prompts) == 3
    assert "Interrupted." in result.output and "Available commands:" in result.output


def test_server_command_uses_new_configuration_and_api(repo, tmp_path, monkeypatch):
    config = tmp_path / "rca.toml"
    config.write_text(f'[server]\nport = 9876\n[security]\ntoken = "{TOKEN}"\n')
    captured = {}

    def run(api, **options):
        captured.update(options)
        with TestClient(api) as client:
            health = client.get("/health").json()
            assert health["service"] == "remote-code-assistant-server"
            response = client.get("/api/v1/projects", headers={"Authorization": f"Bearer {TOKEN}"})
            assert response.json() == {"projects": [repo.name]}

    monkeypatch.setattr("git_sync.cli.producer.uvicorn.run", run)
    result = runner.invoke(app, ["--config", str(config), "server", "--project", str(repo)])
    assert result.exit_code == 0, result.output
    assert captured["port"] == 9876
    assert captured["host"] == "127.0.0.1"


def test_version_and_missing_connection_configuration():
    version = runner.invoke(app, ["--version"])
    assert version.exit_code == 0 and "remote-code-assistant 2.0.0" in version.output
    missing = runner.invoke(app)
    assert missing.exit_code == 2 and "server URL is not configured" in missing.output
