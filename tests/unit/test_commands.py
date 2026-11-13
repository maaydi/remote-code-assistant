import pytest
from fastapi.testclient import TestClient

from conftest import TOKEN, make_service
from git_sync.domain.exceptions import ConfigurationError, NotAGitRepositoryError
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.connection import ServerClient
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.models import ClientMetadata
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


def test_cd_selects_only_known_project_and_keeps_selection_on_error(context, repo):
    context.registry.dispatch(f'/cd "{repo.name}"', context)
    assert context.project == repo.name
    with pytest.raises(ConfigurationError, match="unknown remote project"):
        context.registry.dispatch("/cd ../other", context)
    assert context.project == repo.name


def test_cd_supports_project_names_with_spaces(repo):
    renamed = repo.rename(repo.parent / "my app")
    with ServerClient(
        "http://testserver", TOKEN, metadata=ClientMetadata(),
        http_client=TestClient(create_app(make_service(renamed), TOKEN)),
    ) as connection:
        context = CommandContext(connection, renamed, default_registry())
        context.registry.dispatch('/cd "my app"', context)
        assert context.project == "my app"


def test_cd_invalid_local_repository_does_not_update_metadata(context, tmp_path):
    context.local_project = tmp_path
    with pytest.raises(NotAGitRepositoryError):
        context.registry.dispatch("/cd my-app", context)
    assert context.project is None


@pytest.mark.parametrize("line, message", [
    ("/copilot", "unknown command"),
    ('/cd "unterminated', "invalid command arguments"),
    ("/cd", "usage"),
    ("/fetch --force --skip-conflicts", "mutually exclusive"),
    ("/fetch --bogus", "unknown /fetch option"),
    ("/fetch", "no project selected"),
    ("/status", "no project selected"),
])
def test_invalid_commands_fail_explicitly(context, line, message):
    with pytest.raises(ConfigurationError, match=message):
        context.registry.dispatch(line, context)
