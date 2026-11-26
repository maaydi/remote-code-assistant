import pytest
from fastapi.testclient import TestClient

from conftest import TOKEN, make_service
from git_sync.domain.exceptions import ConfigurationError, ProducerUnavailableError
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.connection import ServerClient
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.shell import open_context
from remote_code_assistant.config import Settings
from remote_code_assistant.models import ClientMetadata, JobLogs, JobResponse, ProjectsResponse
from remote_code_assistant.server.api import create_app


@pytest.fixture
def context(repo):
    app = create_app(make_service(repo), TOKEN)
    with ServerClient(
        "http://testserver", TOKEN, metadata=ClientMetadata(), http_client=TestClient(app),
    ) as connection:
        yield CommandContext(connection, repo, default_registry())


def test_help_reads_registered_strategy_documentation(context, capsys):
    class Example(Command):
        def command(self):
            return "/example"

        def documentation(self):
            return "/example - Documentation from a newly registered strategy."

        def execute(self, context, arguments):
            pass

    context.registry.register(Example())
    context.registry.dispatch("/help", context)
    assert "Documentation from a newly registered strategy." in capsys.readouterr().out
    context.registry.dispatch("/help fetch", context)
    output = capsys.readouterr().out
    assert "/fetch --dry-run" in output and "/example" not in output


@pytest.mark.parametrize("line", ["/cd", "/cd ../other", '/cd "my app"'])
def test_cd_is_disabled_and_does_not_change_session(context, repo, capsys, monkeypatch, line):
    context.connection.metadata.project = repo.name

    def unexpected_discovery():
        pytest.fail("disabled /cd must not contact the server")

    monkeypatch.setattr(context.connection, "projects", unexpected_discovery)
    context.registry.dispatch(line, context)
    assert context.project == repo.name
    assert context.local_project == repo
    assert "/cd is disabled" in capsys.readouterr().out


def test_registry_calls_disable_hook_instead_of_execute(context):
    calls = []

    class Disabled(Command):
        def command(self):
            return "/disabled"

        def documentation(self):
            return "/disabled"

        def is_enabled(self):
            return False

        def on_disable(self, context, arguments):
            calls.append(arguments)

        def execute(self, context, arguments):
            pytest.fail("disabled command must not execute")

    context.registry.register(Disabled())
    context.registry.dispatch("/disabled argument", context)
    assert calls == [["argument"]]


@pytest.mark.parametrize("projects", [[], ["first", "second"]])
def test_connection_rejects_servers_without_exactly_one_project(context, monkeypatch, projects):
    monkeypatch.setattr("remote_code_assistant.client.shell.ServerClient", lambda *args, **kwargs: context.connection)
    monkeypatch.setattr(context.connection, "projects", lambda: ProjectsResponse(projects=projects))
    settings = Settings.model_validate({"client": {"server_url": "http://localhost"}})
    with pytest.raises(ConfigurationError, match="exactly one project"):
        with open_context(settings):
            pytest.fail("invalid project discovery must not open a session")
    assert context.project is None


def test_connection_automatically_selects_project_name_with_spaces(context, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.client.shell.ServerClient", lambda *args, **kwargs: context.connection)
    monkeypatch.setattr(context.connection, "projects", lambda: ProjectsResponse(projects=["my app"]))
    settings = Settings.model_validate({"client": {"server_url": "http://localhost"}})
    with open_context(settings) as opened:
        assert opened.project == "my app"


def test_copilot_preserves_quoted_prompt_and_replays_output(context, repo, monkeypatch, capsys):
    context.connection.metadata.project = repo.name
    requests = []
    job = JobResponse(id="a" * 32, project=repo.name, status="completed")
    monkeypatch.setattr(context.connection, "execute_copilot", lambda request: requests.append(request) or job)
    monkeypatch.setattr(context.connection, "job_logs", lambda job_id, offset: JobLogs(
        lines=["working\n"], next_offset=1, status="completed",
    ))
    monkeypatch.setattr(context.connection, "job", lambda job_id: job)
    context.registry.dispatch('/copilot --prompt "line one\nline two" --model example --timeout 15', context)
    assert requests[0].prompt == "line one\nline two"
    assert requests[0].model == "example" and requests[0].timeout == 15
    assert "working" in capsys.readouterr().out


def test_job_reconnects_without_replaying_received_logs(context, repo, monkeypatch, capsys):
    context.connection.metadata.project = repo.name
    job = JobResponse(id="a" * 32, project=repo.name, status="completed")
    offsets = []

    def logs(job_id, offset):
        offsets.append(offset)
        if len(offsets) == 1:
            return JobLogs(lines=["first\n"], next_offset=1, status="running")
        if len(offsets) == 2:
            raise ProducerUnavailableError("offline")
        return JobLogs(lines=["second\n"], next_offset=2, status="completed")

    monkeypatch.setattr(context.connection, "job_logs", logs)
    monkeypatch.setattr(context.connection, "job", lambda job_id: job)
    monkeypatch.setattr("remote_code_assistant.client.commands.copilot.time.sleep", lambda _: None)
    context.registry.dispatch(f"/job {job.id}", context)
    output = capsys.readouterr().out
    assert offsets == [0, 1, 1]
    assert output.count("first") == output.count("second") == 1


@pytest.mark.parametrize("line, message", [
    ("/copilot", "requires --prompt"),
    ('/cd "unterminated', "invalid command arguments"),
    ("/fetch --force --skip-conflicts", "mutually exclusive"),
    ("/fetch --bogus", "unknown /fetch option"),
    ("/fetch", "no project discovered"),
    ("/status", "no project discovered"),
])
def test_invalid_commands_fail_explicitly(context, line, message):
    with pytest.raises(ConfigurationError, match=message):
        context.registry.dispatch(line, context)
