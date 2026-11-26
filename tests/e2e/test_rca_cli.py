import socket
import threading
import time

import pytest
import uvicorn
from conftest import TOKEN, git, make_service, tree_snapshot, write
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from remote_code_assistant import __version__
from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings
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
        "/help\n/projects\n/status\n/fetch --dry-run\n"
        "/fetch\nn\n/not-a-command\n/help fetch\n/exit\n"
    ))
    assert result.exit_code == 0, result.output
    assert "my-app >" in result.output
    assert "Dry run: no files were changed." in result.output
    assert "Aborted. No files were changed." in result.output
    assert "unknown command '/not-a-command'" in result.output
    assert "Example: /fetch --dry-run" in result.output
    assert tree_snapshot(local) == before


def test_shell_blocks_conflicts_then_force_applies_git_changes(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    write(local, "README.md", "local edit\n")
    index = (local / ".git" / "index").read_bytes()
    head = git(local, "rev-parse", "HEAD")
    result = runner.invoke(app, _options(local, url), input=(
        "/fetch --yes\n/fetch --force\ny\n/exit\n"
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
    dry = runner.invoke(app, [*options, "fetch", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert tree_snapshot(local) == before
    applied = runner.invoke(app, [*options, "fetch", "--yes"])
    assert applied.exit_code == 0, applied.output
    assert tree_snapshot(local) == tree_snapshot(remote)


@pytest.mark.parametrize("use_environment", [False, True])
def test_client_init_discovers_project_and_fetches_from_current_clone(live_rca, monkeypatch, use_environment):
    remote, local, url = live_rca
    _changes(remote)
    monkeypatch.chdir(local / "src" if use_environment else local)
    if use_environment:
        monkeypatch.setenv("RCA_SERVER_URL", url)
        monkeypatch.setenv("RCA_TOKEN", TOKEN)
        options = []
    else:
        options = ["--server-url", url, "--token", TOKEN]
    initialized = runner.invoke(app, ["init", *options])
    assert initialized.exit_code == 0, initialized.output
    assert "Remote project: my-app" in initialized.output
    settings = load_settings()
    assert settings.client.project == local
    assert settings.server.project is None
    assert settings.token == TOKEN
    result = runner.invoke(app, input="/status\n/projects\n/cd other\n/fetch --yes\n/exit\n")
    assert result.exit_code == 0, result.output
    assert "my-app >" in result.output
    assert "/cd is disabled" in result.output
    assert "  my-app" in result.output
    assert tree_snapshot(local) == tree_snapshot(remote)


@pytest.mark.parametrize("existing", [False, True])
def test_init_authentication_failure_does_not_write_configuration(live_rca, monkeypatch, tmp_path, existing):
    _, local, url = live_rca
    monkeypatch.chdir(local)
    target = tmp_path / "failed.toml"
    if existing:
        target.write_text("# existing configuration\n")
    before = target.read_bytes() if existing else None
    result = runner.invoke(app, [
        "init", "--path", str(target), "--server-url", url, "--token", "wrong-token", "--force",
    ])
    assert result.exit_code != 0
    assert "server rejected the token" in result.output
    if existing:
        assert target.read_bytes() == before
    else:
        assert not target.exists()


def test_client_init_requires_local_git_clone(live_rca, tmp_path):
    _, _, url = live_rca
    target = tmp_path / "failed.toml"
    result = runner.invoke(app, [
        "init", "--path", str(target), "--server-url", url, "--token", TOKEN,
    ])
    assert result.exit_code != 0
    assert "not inside a Git working tree" in result.output
    assert not target.exists()


def test_scriptable_commands_reject_explicit_wrong_project(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, [*_options(local, url), "status", "other"])
    assert result.exit_code == 2
    assert "unknown remote project" in result.output


def test_commit_requires_fetch_then_commits_only_in_server_repository(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    remote_head = git(remote, "rev-parse", "HEAD")
    local_head = git(local, "rev-parse", "HEAD")
    options = _options(local, url)

    early = runner.invoke(app, [*options, "commit", "-m", "Remote work", "--yes"])
    assert early.exit_code != 0
    assert "run /fetch before /commit" in early.output
    assert git(remote, "rev-parse", "HEAD") == remote_head

    assert runner.invoke(app, [*options, "fetch", "--yes"]).exit_code == 0
    shell = runner.invoke(app, options, input='/commit -m "Remote work"\nn\n/exit\n')
    assert "Aborted. Nothing was committed." in shell.output
    assert git(remote, "rev-parse", "HEAD") == remote_head

    committed = runner.invoke(app, [*options, "commit", "-m", "Remote work", "--yes"])
    assert committed.exit_code == 0, committed.output
    assert "Nothing was pushed." in committed.output
    assert git(remote, "status", "--porcelain") == ""
    assert git(remote, "log", "-1", "--format=%s") == "Remote work\n"
    assert set(git(remote, "show", "--no-renames", "--name-only", "--format=", "HEAD").split()) == {
        "README.md", "new.bin", "src/legacy/old_service.py", "src/api/old_route.py", "src/api/new_route.py",
    }
    assert git(local, "rev-parse", "HEAD") == local_head
    assert tree_snapshot(local) == tree_snapshot(remote)

    again = runner.invoke(app, [*options, "commit", "-m", "Again", "--yes"])
    assert again.exit_code == 0, again.output
    assert "No remote changes to commit." in again.output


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
    assert prompts == ["my-app > "] * 3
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

    monkeypatch.setattr("remote_code_assistant.server.startup.uvicorn.run", run)
    result = runner.invoke(app, ["--config", str(config), "server", "--project", str(repo)])
    assert result.exit_code == 0, result.output
    assert captured["port"] == 9876
    assert captured["host"] == "127.0.0.1"


def test_version_and_missing_connection_configuration():
    version = runner.invoke(app, ["--version"])
    assert version.exit_code == 0 and f"remote-code-assistant {__version__}" in version.output
    missing = runner.invoke(app)
    assert missing.exit_code == 2 and "server URL is not configured" in missing.output


def test_server_can_select_host_runtime_without_copilot_token(repo, monkeypatch):
    from remote_code_assistant.server.runtime import HostRuntime

    captured = {}
    monkeypatch.setenv("RCA_COPILOT_ENABLED", "true")
    monkeypatch.setenv("RCA_TOKEN", TOKEN)
    for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)

    def runtime(root, settings, **kwargs):
        captured["runtime"] = settings.runtime
        captured["executable"] = settings.executable
        return HostRuntime(root, settings)

    monkeypatch.setattr("remote_code_assistant.server.cli.create_runtime", runtime)
    monkeypatch.setattr("remote_code_assistant.server.startup.uvicorn.run", lambda *args, **kwargs: None)
    result = runner.invoke(app, [
        "server", "--project", str(repo), "--copilot-runtime", "host",
        "--copilot-executable", "custom-copilot",
    ])
    assert result.exit_code == 0, result.output
    assert captured == {"runtime": "host", "executable": "custom-copilot"}
    assert "host execution has no isolation" in result.output
