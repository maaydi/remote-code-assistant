import json
import os
import re
import socket
import threading
import time
from contextlib import contextmanager

import pytest
import uvicorn
from conftest import TOKEN, FakeAgent, commit_all, copilot_agent_config, git, make_service, tree_snapshot, write
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from remote_code_assistant import __version__
from remote_code_assistant.cli.main import app
from remote_code_assistant.config import load_settings
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.jobs import JobManager

runner = CliRunner()


@contextmanager
def serving(api):
    """Run ``api`` on a loopback port; yields its URL."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(api, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("RCA server did not start")
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)


@pytest.fixture
def live_rca(repo_pair):
    remote, local = repo_pair
    with serving(create_app(make_service(remote), TOKEN)) as url:
        yield remote, local, url


@contextmanager
def live_agent(repo_pair, **agent_options):
    """A server with a fake agent that adds ``new.txt``. Yields (remote, local, url, manager)."""
    remote, local = repo_pair
    service = make_service(remote)
    settings = copilot_agent_config(enabled=True, timeout=agent_options.pop("timeout", 30))
    manager = JobManager(service, FakeAgent(remote, **agent_options), settings, "dummy-token")
    with serving(create_app(service, TOKEN, jobs=manager)) as url:
        yield remote, local, url, manager


def _enter(local):
    """Commands run on the project whose folder the current directory is in (the fixture restores the cwd)."""
    os.chdir(local)


def _options(local, url):
    _enter(local)
    return ["--server", url, "--token", TOKEN]


def _strip_ansi(output: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*m", "", output)


def _changes(remote):
    write(remote, "README.md", "updated\n")
    write(remote, "new.bin", bytes(range(256)))
    (remote / "src/legacy/old_service.py").unlink()
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")


def test_shell_preview_decline_and_recover_from_unknown_command(live_rca, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.client.shell._is_interactive", lambda: True)
    remote, local, url = live_rca
    _changes(remote)
    before = tree_snapshot(local)
    result = runner.invoke(
        app,
        _options(local, url),
        input=("/help\n/ls\n/status\n/pull --dry-run\n/pull\nn\n/not-a-command\n/help pull\n/exit\n"),
    )
    assert result.exit_code == 0, result.output
    assert "my-app >" in result.output
    assert "[local] would apply 4 change(s), 0 conflicts. Nothing written." in result.output
    assert "Apply 4 change(s) to your LOCAL working tree? [y/N]:" in result.output
    assert "Aborted. No files were changed." in result.output
    assert "unknown command '/not-a-command'" in result.output
    assert "Example: /pull --dry-run" in result.output
    assert "[remote] 4 pending change(s)" in result.output and "missing locally" in result.output
    assert tree_snapshot(local) == before


def test_shell_blocks_conflicts_then_force_applies_git_changes(live_rca, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.client.shell._is_interactive", lambda: True)
    remote, local, url = live_rca
    _changes(remote)
    write(local, "README.md", "local edit\n")
    index = (local / ".git" / "index").read_bytes()
    head = git(local, "rev-parse", "HEAD")
    result = runner.invoke(app, _options(local, url), input=("/pull --yes\n/pull --force\ny\n/exit\n"))
    assert result.exit_code == 0, result.output
    assert "Nothing was applied" in result.output
    assert "Backup of replaced files" in result.output
    assert tree_snapshot(local) == tree_snapshot(remote)
    assert git(local, "rev-parse", "HEAD") == head
    assert (local / ".git" / "index").read_bytes() == index


def test_scriptable_pull_uses_same_dry_run_and_apply_flow(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    before = tree_snapshot(local)
    options = _options(local, url)
    dry = runner.invoke(app, [*options, "pull", "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert tree_snapshot(local) == before
    applied = runner.invoke(app, [*options, "pull", "--yes"])
    assert applied.exit_code == 0, applied.output
    assert "[local] applied 4 change(s). Review with git diff" in applied.output
    assert tree_snapshot(local) == tree_snapshot(remote)


def test_import_commits_replays_a_linear_series_and_can_follow_up(live_rca):
    remote, local, url = live_rca
    git(remote, "config", "user.name", "Remote Author")
    git(remote, "config", "user.email", "remote@example.com")
    write(local, "local.txt", "local branch work\n")
    commit_all(local, "Local work")
    local_base = git(local, "rev-parse", "HEAD")

    write(remote, "new.bin", b"\0\xff\x02")
    commit_all(remote, "[Feature] Add binary\n\nDetails\n---\nKeep this too")
    write(remote, "README.md", "committed edit\n")
    commit_all(remote, "Update README")
    remote_tip = git(remote, "rev-parse", "HEAD")
    write(remote, "README.md", "uncommitted edit\n")
    write(remote, "untracked.txt", "do not import\n")

    options = _options(local, url)
    missing_base = runner.invoke(app, [*options, "import-commits", "1", "--yes"])
    assert missing_base.exit_code == 2 and "request a larger range" in missing_base.output
    assert git(local, "rev-parse", "HEAD") == local_base
    result = runner.invoke(app, [*options, "import-commits", "2", "--yes"])
    assert result.exit_code == 0, result.output
    assert "imported 2 commit(s)" in result.output
    assert git(local, "rev-parse", "HEAD~2") == local_base
    assert git(local, "rev-parse", "HEAD") != remote_tip
    assert git(remote, "rev-parse", "HEAD") == remote_tip
    author_and_message = "%an <%ae> %aI%n%B"
    assert git(local, "log", "-2", f"--format={author_and_message}") == git(
        remote, "log", "-2", f"--format={author_and_message}",
    )
    assert (local / "new.bin").read_bytes() == b"\0\xff\x02"
    assert (local / "README.md").read_bytes() == b"committed edit\n"
    assert not (local / "untracked.txt").exists()
    assert git(local, "status", "--porcelain") == ""

    git(remote, "add", "README.md")
    git(remote, "commit", "-m", "Follow-up")
    follow_up = runner.invoke(app, options, input="/import-commits 1 --yes\n/exit\n")
    assert follow_up.exit_code == 0, follow_up.output
    assert git(local, "log", "-1", "--format=%s").strip() == "Follow-up"
    assert (local / "README.md").read_bytes() == b"uncommitted edit\n"
    assert not (local / "untracked.txt").exists()


def test_import_commits_stops_on_conflict_and_git_can_abort_the_series(live_rca):
    remote, local, url = live_rca
    write(local, "README.md", "local version\n")
    commit_all(local, "Local work")
    original = git(local, "rev-parse", "HEAD")
    write(remote, "first.txt", "applies cleanly\n")
    commit_all(remote, "First")
    write(remote, "README.md", "server version\n")
    commit_all(remote, "Conflict")
    write(remote, "last.txt", "must not apply yet\n")
    commit_all(remote, "Last")

    result = runner.invoke(app, [*_options(local, url), "import-commits", "3", "--yes"])
    assert result.exit_code == 4, result.output
    assert "git cherry-pick --continue" in result.output and "git cherry-pick --abort" in result.output
    assert git(local, "log", "-1", "--format=%s").strip() == "First"
    assert "UU README.md" in git(local, "status", "--porcelain")
    assert not (local / "last.txt").exists()
    git(local, "cherry-pick", "--abort")
    assert git(local, "rev-parse", "HEAD") == original
    assert git(local, "status", "--porcelain") == ""


@pytest.mark.parametrize("ignored", [False, True])
def test_import_commits_does_not_overwrite_local_files(live_rca, ignored):
    remote, local, url = live_rca
    write(remote, "keep.txt", "server committed version\n")
    commit_all(remote, "Add file")
    if ignored:
        (local / ".git" / "info" / "exclude").write_text("keep.txt\n", encoding="utf-8")
    write(local, "keep.txt", "local work\n")
    original = git(local, "rev-parse", "HEAD")

    result = runner.invoke(app, [*_options(local, url), "import-commits", "1", "--yes"])
    assert result.exit_code == 2, result.output
    assert ("ignored local files" if ignored else "must be clean") in result.output
    assert git(local, "rev-parse", "HEAD") == original
    assert (local / "keep.txt").read_bytes() == b"local work\n"


def test_deprecated_cli_fetch_command_is_removed(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, [*_options(local, url), "fetch", "--yes"])
    assert result.exit_code == 2
    assert "No such command 'fetch'" in result.output


@pytest.mark.parametrize("use_environment", [False, True])
def test_client_init_discovers_project_and_pulls_into_current_clone(live_rca, monkeypatch, use_environment):
    monkeypatch.setattr("remote_code_assistant.client.shell._is_interactive", lambda: True)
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
    assert "Server projects: my-app" in initialized.output
    assert f"Projects root: {local.parent.resolve()}" in initialized.output
    settings = load_settings()
    assert settings.client.projects_root.resolve() == local.parent.resolve()
    assert settings.server.projects_root is None
    assert settings.token == TOKEN
    result = runner.invoke(app, input="/status\n/ls\n/use other\n/pull --yes\n/exit\n")
    assert result.exit_code == 0, result.output
    assert "my-app >" in result.output
    assert 'no project with name "other" on the server' in result.output
    assert "* my-app" in result.output
    assert tree_snapshot(local) == tree_snapshot(remote)


@pytest.mark.parametrize("existing", [False, True])
def test_init_authentication_failure_does_not_write_configuration(live_rca, monkeypatch, tmp_path, existing):
    _, local, url = live_rca
    monkeypatch.chdir(local)
    target = tmp_path / "failed.toml"
    if existing:
        target.write_text("# existing configuration\n")
    before = target.read_bytes() if existing else None
    result = runner.invoke(
        app,
        [
            "init",
            "--path",
            str(target),
            "--server-url",
            url,
            "--token",
            "wrong-token",
            "--force",
        ],
    )
    assert result.exit_code == 3
    assert "server rejected the token" in result.output
    if existing:
        assert target.read_bytes() == before
    else:
        assert not target.exists()


def test_client_init_requires_an_existing_projects_root(live_rca, tmp_path):
    _, _, url = live_rca
    target = tmp_path / "failed.toml"
    result = runner.invoke(
        app,
        [
            "init",
            "--path",
            str(target),
            "--server-url",
            url,
            "--token",
            TOKEN,
            "--projects-root",
            str(tmp_path / "missing"),
        ],
    )
    assert result.exit_code == 2
    assert "projects root is not a directory" in result.output
    assert not target.exists()


def test_scriptable_commands_reject_removed_remote_project_positionals(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, [*_options(local, url), "status", "other"])
    assert result.exit_code == 2
    output = _strip_ansi(result.output)
    assert "Usage: remote-code-assistant status" in output
    assert "deprecated" not in output.lower()


def test_status_marks_each_change_with_its_local_presence_and_writes_nothing(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    write(local, "new.bin", bytes(range(256)))  # identical to the remote file
    write(local, "README.md", "local edit\n")  # differs from both base and remote
    before = tree_snapshot(local)
    options = _options(local, url)

    result = runner.invoke(app, [*options, "status"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    state = {
        name: next(line for line in lines if name in line).split("  ")[-1].strip()
        for name in ("README.md", "new.bin", "old_service.py", "new_route.py")
    }
    assert state == {
        "README.md": "differs locally",
        "new.bin": "in sync",
        "old_service.py": "missing locally",
        "new_route.py": "missing locally",
    }
    assert "[remote] 4 pending change(s) on 'my-app', branch main" in result.output
    assert "[local] 1 of 4 present. Run /pull to bring the rest." in result.output
    assert tree_snapshot(local) == before

    assert runner.invoke(app, [*options, "pull", "--force", "--yes"]).exit_code == 0
    done = runner.invoke(app, [*options, "status"])
    assert "[local] all 4 already present. Nothing to pull." in done.output
    for name in ("README.md", "new.bin", "old_service.py", "new_route.py"):
        assert any(name in line and "in sync" in line for line in done.output.splitlines())


def test_status_without_remote_changes(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, [*_options(local, url), "status"])
    assert result.exit_code == 0 and "[remote] no pending changes." in result.output


def test_checkpoint_requires_pull_then_commits_only_in_server_repository(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    remote_head = git(remote, "rev-parse", "HEAD")
    local_head = git(local, "rev-parse", "HEAD")
    options = _options(local, url)

    early = runner.invoke(app, [*options, "checkpoint", "-m", "Remote work", "--yes"])
    assert early.exit_code == 2
    assert "run /pull before /checkpoint" in early.output
    assert git(remote, "rev-parse", "HEAD") == remote_head

    assert runner.invoke(app, [*options, "pull", "--yes"]).exit_code == 0
    shell = runner.invoke(app, options, input='/checkpoint -m "Remote work"\nn\n/exit\n')
    assert "Commit 4 file(s) in the REMOTE server repository? [y/N]:" in shell.output
    assert "Aborted. Nothing was committed." in shell.output
    assert git(remote, "rev-parse", "HEAD") == remote_head

    committed = runner.invoke(app, [*options, "checkpoint", "-m", "Remote work", "--yes"])
    assert committed.exit_code == 0, committed.output
    assert re.search(
        r"\[remote\] committed [0-9a-f]{7} on main \(\d+ file\(s\)\)\. Nothing was pushed\.", committed.output
    )
    assert git(remote, "status", "--porcelain") == ""
    assert git(remote, "log", "-1", "--format=%s") == "Remote work\n"
    assert set(git(remote, "show", "--no-renames", "--name-only", "--format=", "HEAD").split()) == {
        "README.md",
        "new.bin",
        "src/legacy/old_service.py",
        "src/api/old_route.py",
        "src/api/new_route.py",
    }
    assert git(local, "rev-parse", "HEAD") == local_head
    assert tree_snapshot(local) == tree_snapshot(remote)

    again = runner.invoke(app, [*options, "checkpoint", "-m", "Again", "--yes"])
    assert again.exit_code == 0, again.output
    assert "[remote] no remote changes to commit." in again.output


def test_shell_ctrl_c_does_not_end_session_and_eof_exits(live_rca, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.client.shell._is_interactive", lambda: True)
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
    assert "Interrupted." in result.output and "Commands:" in result.output


# ------------------------------------------------------- command language (WS1)
def test_help_screens_use_the_new_vocabulary_and_hide_deprecated_names(live_rca):
    _, local, url = live_rca
    top = runner.invoke(app, ["--help"])
    assert top.exit_code == 0
    top_help = _strip_ansi(top.output)
    for name in (
        "pull",
        "diff",
        "undo",
        "run",
        "logs",
        "jobs",
        "cancel",
        "checkpoint",
        "commit",
        "prompts",
        "status",
        "ls",
    ):
        assert re.search(rf"^[│ ]\s*{name}\s", top_help, re.M), name
    for name in ("fetch", "copilot", "job", "projects", "use"):
        assert not re.search(rf"^[│ ]\s*{name}\s", top_help, re.M), name
    shell = runner.invoke(app, _options(local, url), input="/help\n/exit\n").output
    for word in ("fetch", "producer", "consumer", "change set", "copilot"):
        assert word not in shell.lower().split("commands:", 1)[1], word
    for section in ("Session", "Inspect", "Run", "Sync", "Remote Git"):
        assert f"\n{section}\n" in shell


def test_mutating_output_names_its_side_and_never_colors_a_pipe(live_rca, monkeypatch):
    remote, local, url = live_rca
    _changes(remote)
    monkeypatch.delenv("NO_COLOR", raising=False)
    options = _options(local, url)
    pulled = runner.invoke(app, [*options, "pull", "--yes"])
    assert "[local] applied" in pulled.output
    assert runner.invoke(app, [*options, "checkpoint", "-m", "x", "--yes"]).output.count("[remote] committed") == 1
    assert "\x1b[" not in pulled.output


def test_cli_commit_commits_the_last_pull_locally_and_never_pushes(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    options = _options(local, url)
    assert runner.invoke(app, [*options, "pull", "--yes"]).exit_code == 0
    committed = runner.invoke(app, [*options, "commit", "-m", "Review me", "--yes"])
    assert committed.exit_code == 0, committed.output
    assert "[local] committed" in committed.output and "Nothing was pushed." in committed.output
    assert git(local, "log", "-1", "--format=%s").strip() == "Review me"
    assert git(local, "status", "--porcelain") == ""
    again = runner.invoke(app, [*options, "commit", "-m", "again", "--yes"])
    assert "already committed" in again.output


def test_cli_commit_requires_a_message():
    result = runner.invoke(app, ["commit"])
    assert result.exit_code == 2


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "--prompt", "first", "--prompt", "second"],
        ["run", "--prompt", "task", "--allow-all", "--allow-all"],
        ["run", "--prompt", "task", "--fusion-tier", "high", "--fusion-tier", "max"],
        ["pull", "--yes", "-y"],
        ["pull", "-yy"],
        ["pull", "--untracked", "--no-untracked"],
        ["checkpoint", "-m", "first", "--message=second"],
        ["--server", "http://first", "--server", "http://second", "status"],
    ],
)
def test_cli_rejects_repeated_options_before_connecting(arguments):
    result = runner.invoke(app, arguments)
    assert result.exit_code == 2, result.output
    assert "duplicate option" in result.output


def test_cli_accepts_option_values_that_look_like_options(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, [*_options(local, url), "run", "--prompt", "--dry-run", "--dry-run"])
    assert result.exit_code != 2, result.output
    assert "duplicate option" not in result.output


def test_piped_shell_exits_on_failure_and_does_not_run_later_commands(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, _options(local, url), input="/pull --bogus\n/help\n/exit\n")
    assert result.exit_code == 2, result.output
    assert "unknown option --bogus" in result.output
    assert "Commands:" not in result.output


def test_piped_shell_returns_command_failure_exit_code(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    write(local, "README.md", "conflict\n")
    result = runner.invoke(app, _options(local, url), input="/pull --yes\n/exit\n")
    assert result.exit_code == 4, result.output
    assert "Nothing was applied" in result.output


def test_piped_shell_returns_failed_job_exit_code(repo_pair):
    with live_agent(repo_pair, code=3) as (_, local, url, _):
        result = runner.invoke(app, _options(local, url), input='/run "task"\n/help\n')
    assert result.exit_code == 5, result.output
    assert "[remote] failed" in result.output
    assert "Commands:" not in result.output


def test_exit_code_3_when_the_server_is_unreachable_or_rejects_the_token(live_rca):
    _, local, url = live_rca
    _enter(local)
    unreachable = runner.invoke(app, ["--server", "http://127.0.0.1:1", "--token", TOKEN, "status"])
    assert unreachable.exit_code == 3 and "cannot reach server" in unreachable.output
    rejected = runner.invoke(app, ["--server", url, "--token", "wrong", "status"])
    assert rejected.exit_code == 3 and "rejected the token" in rejected.output


def test_exit_code_4_when_a_pull_is_blocked_by_conflicts(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    write(local, "README.md", "local edit\n")
    result = runner.invoke(app, [*_options(local, url), "pull", "--yes"])
    assert result.exit_code == 4, result.output
    assert "Nothing was applied" in result.output


def test_exit_codes_1_and_2_for_failed_and_misused_commands(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    options = _options(local, url)
    declined = runner.invoke(app, [*options, "pull"], input="n\n")
    assert declined.exit_code == 1 and "Aborted. No files were changed." in declined.output
    no_agent = runner.invoke(app, [*options, "logs", "a" * 32])
    assert no_agent.exit_code == 1 and "HTTP 503" in no_agent.output
    assert runner.invoke(app, [*options, "pull", "--force", "--skip-conflicts"]).exit_code == 2
    assert runner.invoke(app, [*options, "run"]).exit_code == 2
    assert runner.invoke(app, [*options, "logs", "not-an-id"]).exit_code == 2


def test_exit_code_130_when_interrupted(live_rca, monkeypatch):
    _, local, url = live_rca

    def interrupted(self, include_untracked=True):
        raise KeyboardInterrupt

    monkeypatch.setattr("remote_code_assistant.client.http.HttpClient.detailed_status", interrupted)
    result = runner.invoke(app, [*_options(local, url), "status"])
    assert result.exit_code == 130 and "Interrupted." in result.output


def test_status_renders_git_state_groups(live_rca):
    remote, local, url = live_rca
    write(remote, "README.md", "staged\n")
    git(remote, "add", "README.md")
    write(remote, "README.md", "staged and unstaged\n")
    write(remote, "new.txt", "untracked\n")
    (remote / "docs" / "guide.txt").unlink()
    git(remote, "mv", "src/api/old_route.py", "src/api/new_route.py")
    result = runner.invoke(app, [*_options(local, url), "status"])
    assert result.exit_code == 0, result.output
    for label in ("Staged:", "Unstaged:", "Untracked:", "Renamed:", "Deleted:"):
        assert label in result.output
    assert "[remote] 4 pending change(s)" in result.output
    assert "[local] 0 of 4 present." in result.output


def test_run_logs_jobs_through_the_cli_and_rejects_removed_commands(repo_pair):
    with live_agent(repo_pair) as (remote, local, url, manager):
        options = _options(local, url)
        ran = runner.invoke(app, [*options, "run", "Add a file", "--agent", "copilot"])
        assert ran.exit_code == 0, ran.output
        job_id = next(iter(manager.jobs))
        assert f"[remote] job {job_id}  agent=copilot" in ran.output
        assert "[remote] completed · 0 modified, 1 added, 0 deleted · snapshot" in ran.output
        assert "Next: /pull" in ran.output
        assert "Request key" not in ran.output and "Job ID" not in ran.output

        listed = runner.invoke(app, [*options, "jobs"])
        assert listed.exit_code == 0 and job_id[:12] in listed.output and "1 file(s)" in listed.output
        detail = runner.invoke(app, [*options, "jobs", job_id[:8]])
        assert detail.exit_code == 0 and f"job {job_id}" in detail.output and "A  new.txt" in detail.output
        replay = runner.invoke(app, [*options, "logs", job_id])
        assert replay.exit_code == 0 and "[REDACTED]" in replay.output
        followed = runner.invoke(app, [*options, "logs", job_id, "--follow"])
        assert followed.exit_code == 0 and "[remote] completed" in followed.output

        assert runner.invoke(app, [*options, "pull", "--yes"]).exit_code == 0
        assert (local / "new.txt").read_text() == "agent output"

        old_job = runner.invoke(app, [*options, "job", job_id])
        assert old_job.exit_code == 2 and "No such command 'job'" in old_job.output
        old_run = runner.invoke(app, [*options, "copilot", "--prompt", "again", "--dry-run"])
        assert old_run.exit_code == 2 and "No such command 'copilot'" in old_run.output


def test_exit_code_5_when_the_agent_fails(repo_pair):
    with live_agent(repo_pair, code=3) as (_, local, url, _):
        result = runner.invoke(app, [*_options(local, url), "run", "task"])
        assert result.exit_code == 5, result.output
        assert "[remote] failed" in result.output and "exited with code 3" in result.output
        assert "Next: /status" in result.output


def test_exit_code_6_when_the_job_times_out(repo_pair):
    with live_agent(repo_pair, delay=20, timeout=1) as (_, local, url, _):
        result = runner.invoke(app, [*_options(local, url), "run", "task"])
        assert result.exit_code == 6, result.output
        assert "[remote] timed out" in result.output


def test_exit_code_7_when_the_job_is_cancelled(repo_pair):
    with live_agent(repo_pair, delay=20) as (_, local, url, manager):
        outcome = {}
        thread = threading.Thread(
            target=lambda: outcome.update(result=runner.invoke(app, [*_options(local, url), "run", "task"])),
        )
        thread.start()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any(j.response.status == "running" for j in manager.jobs.values()):
            time.sleep(0.05)
        cancelled = runner.invoke(app, [*_options(local, url), "cancel", next(iter(manager.jobs))[:8]])
        assert cancelled.exit_code == 0 and "cancellation requested" in cancelled.output
        thread.join(timeout=20)
        assert outcome["result"].exit_code == 7, outcome["result"].output
        assert "[remote] cancelled" in outcome["result"].output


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
    result = runner.invoke(app, ["--config", str(config), "server", "--projects-root", str(repo.parent)])
    assert result.exit_code == 0, result.output
    assert f"serving projects from {repo.parent.resolve()} (1 found: {repo.name})" in result.output
    assert captured["port"] == 9876
    assert captured["host"] == "127.0.0.1"


def test_version_and_missing_connection_configuration():
    version = runner.invoke(app, ["--version"])
    assert version.exit_code == 0 and f"remote-code-assistant {__version__}" in version.output
    missing = runner.invoke(app)
    assert missing.exit_code == 2 and "server URL is not configured" in missing.output


# ------------------------------------------------------------ diagnostics (WS4)
def _closed_port_url():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def test_shell_banner_names_the_agent_and_points_to_doctor(repo_pair):
    with live_agent(repo_pair) as (_, local, url, _):
        result = runner.invoke(app, _options(local, url), input="/exit\n")
    assert result.exit_code == 0, result.output
    assert re.search(r"Agent {4}copilot fake 1 \(docker\)\W+ready", result.output), result.output
    assert "/help for commands, /doctor if something looks wrong." in result.output


def test_shell_banner_says_when_the_agent_is_disabled(live_rca):
    _, local, url = live_rca
    result = runner.invoke(app, _options(local, url), input="/exit\n")
    assert re.search(r"Agent {4}copilot\W+disabled on the server", result.output), result.output


def test_slash_info_and_doctor_work_in_the_shell(repo_pair):
    with live_agent(repo_pair) as (_, local, url, _):
        result = runner.invoke(app, _options(local, url), input="/info\n/doctor\n/exit\n")
    assert result.exit_code == 0, result.output
    assert "API v1" in result.output and "1000 jobs kept" in result.output
    assert "Server reachable" in result.output and "copilot fake 1 (docker) is ready" in result.output


def test_scriptable_info(repo_pair):
    with live_agent(repo_pair) as (_, local, url, _):
        result = runner.invoke(app, [*_options(local, url), "info"])
    assert result.exit_code == 0, result.output
    assert url in result.output and f"client {__version__}" in result.output and "ready" in result.output


def test_doctor_json_on_a_healthy_setup_exits_0(repo_pair):
    with live_agent(repo_pair) as (_, local, url, _):
        result = runner.invoke(app, [*_options(local, url), "doctor", "--json"])
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["ok"] is True
    assert {check["id"]: check["status"] for check in document["checks"]} == {
        "server": "ok",
        "token": "ok",
        "project": "ok",
        "tls": "ok",
        "version": "ok",
        "projects_root": "ok",
        "local_repo": "ok",
        "git": "ok",
        "agent": "ok",
        "remote_tree": "ok",
    }
    assert document["server"]["url"] == url and document["server"]["version"] == __version__


def test_doctor_with_only_warnings_exits_0(live_rca):
    _, local, url = live_rca  # the agent is disabled on this server: a warning, not a failure
    result = runner.invoke(app, [*_options(local, url), "doctor"])
    assert result.exit_code == 0, result.output
    assert "disabled on the server" in result.output and "Fix:" in result.output


def test_doctor_reports_an_unreachable_server_and_exits_1(repo_pair):
    _, local = repo_pair
    url = _closed_port_url()
    result = runner.invoke(app, [*_options(local, url), "doctor"])
    assert result.exit_code == 1, result.output
    assert "Server reachable" in result.output and "cannot reach server" in result.output
    assert "Fix: Is `rca server` running?" in result.output
    as_json = runner.invoke(app, [*_options(local, url), "doctor", "--json"])
    assert as_json.exit_code == 1
    checks = {check["id"]: check["status"] for check in json.loads(as_json.stdout)["checks"]}
    assert checks["server"] == "fail" and checks["token"] == checks["agent"] == "skip"
    assert checks["git"] == checks["projects_root"] == "ok"
    assert checks["local_repo"] == "skip"  # which project this folder is comes from the server


def test_doctor_with_no_server_configured_is_a_finding_not_a_usage_error(repo_pair):
    _, local = repo_pair
    _enter(local)
    result = runner.invoke(app, ["doctor"])
    assert result.exit_code == 1, result.output
    assert "no server URL is configured" in result.output and "rca init --server-url" in result.output


def test_doctor_names_a_wrong_token(live_rca):
    _, local, url = live_rca
    _enter(local)
    result = runner.invoke(app, ["--server", url, "--token", "wrong-token-0123456789", "doctor"])
    assert result.exit_code == 1, result.output  # doctor's own contract: 0 or 1, never 3
    assert "rejected the token" in result.output and "Use the same RCA_TOKEN on both machines" in result.output


# ------------------------------------------------------------- release 3.1
def test_diff_then_pull_then_undo_through_the_cli(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    before = tree_snapshot(local)
    options = _options(local, url)

    diff = runner.invoke(app, [*options, "diff"])
    assert diff.exit_code == 0, diff.output
    assert "--- a/README.md (local)" in diff.output and "+updated" in diff.output
    assert "Binary files differ" in diff.output and "nothing was written" in diff.output
    only = runner.invoke(app, [*options, "diff", "README.md"])
    assert "new.bin" not in only.output and "+updated" in only.output
    against_head = runner.invoke(app, [*options, "diff", "--remote", "src"])
    assert against_head.exit_code == 0 and "compared with the server's last commit" in against_head.output
    assert tree_snapshot(local) == before

    assert runner.invoke(app, [*options, "pull", "--yes"]).exit_code == 0
    assert tree_snapshot(local) == tree_snapshot(remote)
    preview = runner.invoke(app, [*options, "undo", "--dry-run"])
    assert preview.exit_code == 0 and "nothing was written" in preview.output
    undone = runner.invoke(app, [*options, "undo", "--yes"])
    assert undone.exit_code == 0, undone.output
    assert "[local] restored" in undone.output
    assert tree_snapshot(local) == before
    assert "nothing to undo" in runner.invoke(app, [*options, "undo"]).output


def test_undo_exits_4_when_a_file_changed_after_the_pull(live_rca):
    remote, local, url = live_rca
    _changes(remote)
    options = _options(local, url)
    assert runner.invoke(app, [*options, "pull", "--yes"]).exit_code == 0
    write(local, "README.md", "edited after the pull\n")
    blocked = runner.invoke(app, [*options, "undo", "--yes"])
    assert blocked.exit_code == 4, blocked.output
    assert (local / "README.md").read_text() == "edited after the pull\n"
    assert runner.invoke(app, [*options, "undo", "--yes", "--force"]).exit_code == 0


def test_a_live_job_streams_over_sse_with_the_same_result_as_polling(repo_pair):
    with live_agent(repo_pair) as (_, local, url, _):
        options = _options(local, url)
        streamed = runner.invoke(app, [*options, "run", "task one"])
        polled = runner.invoke(app, [*options, "run", "task two", "--poll"])
        assert streamed.exit_code == polled.exit_code == 0
        for result in (streamed, polled):
            assert "[REDACTED]" in result.output and "[remote] completed" in result.output
        assert (
            "[REDACTED]"
            in runner.invoke(
                app,
                [
                    *options,
                    "logs",
                    "--follow",
                    "--poll",
                    next(line.split()[2] for line in streamed.output.splitlines() if line.startswith("[remote] job ")),
                ],
            ).output
        )


def test_the_shell_stays_plain_when_it_is_not_a_terminal(live_rca, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.client.shell._is_interactive", lambda: True)
    _, local, url = live_rca
    result = runner.invoke(app, [*_options(local, url), "--plain"], input="/help diff\n/exit\n")
    assert result.exit_code == 0, result.output
    assert "/diff [path] [--remote]" in result.output and "remote-code-assistant[tui]" not in result.output
