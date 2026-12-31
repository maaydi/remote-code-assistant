"""The optional prompt_toolkit front end: completion, multi-line entry, toolbar and fallbacks."""

import threading

import pytest

pytest.importorskip("prompt_toolkit")

from conftest import TOKEN, FakeAgent, copilot_agent_config, make_service  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from prompt_toolkit.completion import CompleteEvent  # noqa: E402
from prompt_toolkit.document import Document  # noqa: E402
from prompt_toolkit.formatted_text import fragment_list_to_text  # noqa: E402
from prompt_toolkit.input import create_pipe_input  # noqa: E402
from prompt_toolkit.output import DummyOutput  # noqa: E402

from remote_code_assistant.cli import output  # noqa: E402
from remote_code_assistant.client import shell, tui  # noqa: E402
from remote_code_assistant.client.commands import default_registry  # noqa: E402
from remote_code_assistant.client.commands.base import Command  # noqa: E402
from remote_code_assistant.client.context import CommandContext  # noqa: E402
from remote_code_assistant.client.http import HttpClient  # noqa: E402
from remote_code_assistant.domain.exceptions import ServerUnavailableError  # noqa: E402
from remote_code_assistant.models import ClientMetadata, JobResponse  # noqa: E402
from remote_code_assistant.server.api import create_app  # noqa: E402
from remote_code_assistant.server.jobs import JobManager  # noqa: E402
from remote_code_assistant.server.projects import ProjectRegistry, ProjectRuntime  # noqa: E402


@pytest.fixture
def context(repo):
    app = create_app(make_service(repo), TOKEN)
    with HttpClient(
        "http://testserver", TOKEN, metadata=ClientMetadata(project=repo.name), http_client=TestClient(app),
    ) as connection:
        yield CommandContext(connection, repo.parent, default_registry())


def job(job_id, status="running"):
    return JobResponse(id=job_id, project="my-app", status=status)


def complete(context, activity, text):
    completer = tui.RcaCompleter(context, activity)
    return list(completer.get_completions(Document(text), CompleteEvent()))


def names(completions):
    return [c.text for c in completions]


# -------------------------------------------------------------- pure helpers
@pytest.mark.parametrize("text, expected", [
    ("/run hello", False),
    ('/run "unfinished', True),
    ("/run 'unfinished", True),
    ('/run "closed"', False),
    ("/run one \\", True),
    ("/run one \\\\", False),  # an escaped backslash ends the line
    ("", False),
])
def test_needs_continuation(text, expected):
    assert tui.needs_continuation(text) is expected


def test_submission_joins_backslash_continued_lines_and_keeps_quoted_newlines():
    assert tui.submission('/run first \\\nsecond') == "/run first second"
    assert tui.submission('/run "line one\nline two"') == '/run "line one\nline two"'
    assert tui.submission("  /status \n") == "/status"


# ---------------------------------------------------------------- completion
def test_command_names_complete_without_aliases(context):
    activity = tui.Activity(context)
    assert "/pull" in names(complete(context, activity, "/pu"))
    assert "/undo" in names(complete(context, activity, "/un")) and "/diff" in names(complete(context, activity, "/di"))
    everything = names(complete(context, activity, "/"))
    assert not {"/fetch", "/copilot", "/job", "/cd", "/quit"} & set(everything)
    assert "/commit" in everything
    assert set(everything) == set(context.registry.visible_names())


def test_completions_describe_the_command(context):
    pull = next(c for c in complete(context, tui.Activity(context), "/pul") if c.text == "/pull")
    assert "Preview, confirm and apply" in pull.display_meta_text


def test_options_complete_from_the_commands_own_documentation(context):
    activity = tui.Activity(context)
    assert names(complete(context, activity, "/pull --")) == [
        "--job", "--to-branch", "--as-patch", "--dry-run", "--force", "--skip-conflicts", "--yes", "--no-untracked",
    ]
    assert names(complete(context, activity, "/pull --sk")) == ["--skip-conflicts"]
    assert "--remote" in names(complete(context, activity, "/diff --r"))
    assert "--follow" in names(complete(context, activity, "/logs abcd --f"))
    assert complete(context, activity, "/pull x --") != []  # still offered after other arguments
    assert complete(context, activity, "/nosuch --") == []


def test_job_ids_complete_from_the_servers_job_list(context):
    activity = tui.Activity(context)
    activity.jobs = [job("a" * 32, "completed"), job("b" * 32)]
    ids = complete(context, activity, "/logs ")
    assert [(c.text, c.display_meta_text) for c in ids] == [("a" * 12, "completed"), ("b" * 12, "running")]
    assert names(complete(context, activity, "/cancel bb")) == ["b" * 12]
    assert names(complete(context, activity, "/jobs c")) == []


def test_project_and_help_arguments_complete(context):
    activity = tui.Activity(context)
    assert names(complete(context, activity, "/use ")) == [context.project]
    assert "pull" in names(complete(context, activity, "/help pu"))
    assert names(complete(context, activity, "/run --agent ")) == ["copilot", "claude"]
    assert names(complete(context, activity, "/run --agent cl")) == ["claude"]
    caps = context.connection.capabilities()
    context.capabilities = caps.model_copy(update={
        "agents": [
            caps.agents[0].model_copy(update={"name": "claude", "enabled": True}),
            caps.agents[0].model_copy(update={"name": "copilot", "enabled": False}),
        ]
    })
    assert names(complete(context, activity, "/run --agent ")) == ["claude"]


def test_plain_text_and_multiline_entries_are_not_completed(context):
    activity = tui.Activity(context)
    assert complete(context, activity, "hello") == []
    assert complete(context, activity, '/run "line one\n/pu') == []


def test_a_command_may_declare_what_its_argument_is():
    class Example(Command):
        def command(self):
            return "/example"

        def documentation(self):
            return "/example [--fast] [--no-cache] - Do it. Example: /example --fast"

        def execute(self, context, arguments):
            pass

    assert Example().options() == ("--fast", "--no-cache")
    assert Example().completes() is None


# ------------------------------------------------------------------ activity
def test_activity_tracks_the_running_job_and_server_reachability(context, monkeypatch):
    activity = tui.Activity(context)
    assert activity.running is None
    activity.jobs = [job("a" * 32, "completed"), job("b" * 32, "pending")]
    assert activity.running.id == "b" * 32
    capabilities = context.connection.capabilities()
    context.capabilities = capabilities.model_copy(
        update={"agents": [capabilities.agents[0].model_copy(update={"enabled": True})]},
    )

    def down():
        raise ServerUnavailableError("offline")

    monkeypatch.setattr(context.connection, "jobs", down)
    activity.refresh()
    assert activity.reachable is False
    assert activity.jobs  # the last known list stays usable for completion


def test_activity_checks_health_without_polling_jobs_when_execution_is_disabled(repo, monkeypatch):
    service = make_service(repo)
    enabled = copilot_agent_config(enabled=True)
    jobs = JobManager(service, FakeAgent(repo), enabled, None, name="active")
    app = create_app(ProjectRegistry([
        ProjectRuntime("sync-only", service),
        ProjectRuntime("active", service, jobs, enabled),
    ]), TOKEN)
    requests = []
    with TestClient(app) as api, HttpClient(
        "http://testserver", TOKEN, metadata=ClientMetadata(project="sync-only"), http_client=api,
    ) as connection:
        api.event_hooks["response"].append(lambda response: requests.append(
            (response.request.url.path, response.status_code),
        ))
        context = CommandContext(connection, repo.parent, default_registry(), capabilities=connection.capabilities())
        activity = tui.Activity(context)
        requests.clear()
        activity.refresh()
        activity.refresh()
        assert requests == [("/health", 200), ("/health", 200)]
        assert "agent execution disabled" in toolbar_text(context, activity, monkeypatch)

        connection.metadata.project = "active"
        context.capabilities = None
        requests.clear()
        activity.refresh()
        activity.refresh()
        assert requests == [("/api/v1/capabilities", 200), ("/api/v1/jobs", 200), ("/api/v1/jobs", 200)]
        assert "no job running" in toolbar_text(context, activity, monkeypatch)


def test_activity_refreshes_in_the_background_and_stops(context):
    activity = tui.Activity(context)
    refreshed = threading.Event()
    activity.refresh = refreshed.set  # type: ignore[method-assign]
    activity.start(interval=0.01)
    assert refreshed.wait(5)
    activity.stop()


def toolbar_text(context, activity, monkeypatch, typed=""):
    class App:
        class current_buffer:  # noqa: N801
            text = typed

    monkeypatch.setattr(tui, "get_app", lambda: App)
    return fragment_list_to_text(tui.toolbar(context, activity))


def test_toolbar_shows_project_server_and_the_running_job(context, monkeypatch):
    activity = tui.Activity(context)
    idle = toolbar_text(context, activity, monkeypatch)
    assert context.project in idle and "http://testserver" in idle and "no job running" in idle
    activity.jobs = [job("c" * 32)]
    assert f"job {'c' * 12} running" in toolbar_text(context, activity, monkeypatch)
    activity.reachable = False
    assert "server not answering" in toolbar_text(context, activity, monkeypatch)
    assert "continuing" in toolbar_text(context, activity, monkeypatch, typed='/run "open')


# --------------------------------------------------------- real key handling
def read_with_keys(context, keys):
    with create_pipe_input() as pipe:
        reader = tui.TuiReader(context, pt_input=pipe, pt_output=DummyOutput())
        pipe.send_text(keys)
        return reader.read("my-app > ")


def test_enter_submits_a_complete_command(context):
    assert read_with_keys(context, "/status\r") == "/status"


def test_enter_continues_inside_an_open_quote_and_submits_once_it_is_closed(context):
    assert read_with_keys(context, '/run "first line\rsecond line"\r') == '/run "first line\nsecond line"'


def test_backslash_enter_continues_the_command_line(context):
    assert read_with_keys(context, "/run task \\\r--dry-run\r") == "/run task --dry-run"


def test_escape_enter_inserts_a_newline_instead_of_submitting(context):
    assert read_with_keys(context, '/run "a\x1b\rb"\r') == '/run "a\nb"'


def test_history_is_kept_in_the_user_config_directory_and_can_be_switched_off(context, monkeypatch, tmp_path):
    read_with_keys(context, "/status\r")
    path = tui.history_path()
    assert path.is_file() and "/status" in path.read_text(encoding="utf-8")
    assert path.is_relative_to(tmp_path)
    monkeypatch.setenv("RCA_NO_HISTORY", "1")
    assert tui.history_path() is None
    path.unlink()
    read_with_keys(context, "/info\r")
    assert not path.exists()


def test_history_survives_between_sessions(context):
    read_with_keys(context, "/status\r")
    with create_pipe_input() as pipe:
        reader = tui.TuiReader(context, pt_input=pipe, pt_output=DummyOutput())
    assert "/status" in list(reader.session.history.load_history_strings())


# ----------------------------------------------------------------- fallbacks
def test_non_interactive_sessions_and_plain_mode_use_input(context, monkeypatch):
    monkeypatch.setattr(shell.sys.stdin, "isatty", lambda: True, raising=False)
    assert isinstance(shell.open_reader(context, interactive=False, plain=False), shell.PlainReader)
    assert isinstance(shell.open_reader(context, interactive=True, plain=True), shell.PlainReader)


def test_a_pipe_is_never_driven_by_the_rich_prompt(context, monkeypatch):
    monkeypatch.setattr(shell.sys.stdin, "isatty", lambda: False, raising=False)
    assert isinstance(shell.open_reader(context, interactive=True, plain=False), shell.PlainReader)


def test_the_rich_prompt_is_used_on_a_real_terminal(context, monkeypatch):
    monkeypatch.setattr(shell.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(shell.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(tui, "PromptSession", lambda **kwargs: object())
    reader = shell.open_reader(context, interactive=True, plain=False)
    try:
        assert isinstance(reader, tui.TuiReader)
        assert output._rich_requested is True
    finally:
        output.request_rich(False)


def test_a_missing_prompt_toolkit_falls_back_with_an_install_hint(context, monkeypatch, capsys):
    monkeypatch.setattr(shell.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(shell.sys.stdout, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(shell.importlib.util, "find_spec", lambda name: None)
    assert isinstance(shell.open_reader(context, interactive=True, plain=False), shell.PlainReader)
    assert "remote-code-assistant[tui]" in capsys.readouterr().out


def test_a_console_that_cannot_be_driven_falls_back_with_a_warning(context, monkeypatch, capsys):
    monkeypatch.setattr(shell.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(shell.sys.stdout, "isatty", lambda: True, raising=False)

    def broken(**kwargs):
        raise OSError("not a console")

    monkeypatch.setattr(tui, "PromptSession", broken)
    assert isinstance(shell.open_reader(context, interactive=True, plain=False), shell.PlainReader)
    assert "rich prompt is unavailable" in capsys.readouterr().err
    assert output._rich_requested is False


# -------------------------------------------------------------------- tables
def test_job_list_is_a_table_only_in_the_rich_session(context, monkeypatch, capsys):
    from remote_code_assistant.models import JobsResponse

    monkeypatch.setattr(context.connection, "jobs", lambda: JobsResponse(jobs=[job("a" * 32, "completed")]))
    context.registry.dispatch("/jobs", context)
    plain = capsys.readouterr().out
    assert "  " + "a" * 12 + "  completed" in plain and "STATUS" not in plain

    monkeypatch.setattr(output, "rich_console", lambda: __import__("rich.console", fromlist=["Console"]).Console(width=100))
    context.registry.dispatch("/jobs", context)
    table = capsys.readouterr().out
    assert "STATUS" in table and "a" * 12 in table and "completed" in table


def test_rich_is_off_for_scripts_and_no_color(monkeypatch):
    output.request_rich(False)
    assert output.rich_console() is None
    output.request_rich(True)
    try:
        monkeypatch.setattr(output.sys.stdout, "isatty", lambda: True, raising=False)
        monkeypatch.setenv("NO_COLOR", "1")
        assert output.rich_console() is None
        monkeypatch.delenv("NO_COLOR")
        assert output.rich_console() is not None
    finally:
        output.request_rich(False)
