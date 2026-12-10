import json
from datetime import UTC, datetime

import pytest
import typer
from conftest import TOKEN, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant import __version__
from remote_code_assistant.cli import output
from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.registry import Alias, CommandRegistry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.client.shell import open_context
from remote_code_assistant.config import Settings
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerError, ServerUnavailableError
from remote_code_assistant.domain.models import ChangeSummary, FileChangeSummary, RepositoryInfo
from remote_code_assistant.models import (
    AgentCapability,
    CapabilitiesResponse,
    ClientMetadata,
    JobLogs,
    JobResponse,
    JobsResponse,
    LimitsInfo,
    ProjectsResponse,
)
from remote_code_assistant.server.api import create_app

JOB_ID = "a" * 32


@pytest.fixture
def context(repo):
    app = create_app(make_service(repo), TOKEN)
    with HttpClient(
        "http://testserver", TOKEN, metadata=ClientMetadata(), http_client=TestClient(app),
    ) as connection:
        yield CommandContext(connection, repo, default_registry())


@pytest.fixture
def session(context, repo):
    """A context with the project discovered, as ``open_context`` leaves it."""
    context.connection.metadata.project = repo.name
    return context


def no_network(context, monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("this command must not contact the server")

    monkeypatch.setattr(context.connection, "_request", fail)


def run_line(context, line):
    context.registry.dispatch(line, context)


def finished_job(repo, status="completed", **fields):
    return JobResponse(id=JOB_ID, project=repo.name, status=status, **fields)


def job_with_changes(repo, operations):
    files = []
    for index, operation in enumerate(operations):
        old = f"old{index}.txt" if operation == "renamed" else None
        sums = {} if operation == "deleted" else {"mode": "100644", "size": 1, "sha256": "0" * 64, "oid": "1" * 40}
        files.append(FileChangeSummary(path=f"f{index}.txt", operation=operation, old_path=old, **sums))
    summary = ChangeSummary(
        repository=RepositoryInfo(name=repo.name), created_at="2026-01-01T00:00:00Z", files=files,
    )
    return finished_job(repo, changes=summary, change_id="9c1e" + "0" * 28)


# ------------------------------------------------------------------------ help
def test_help_reads_registered_strategy_documentation(context, capsys):
    class Example(Command):
        def command(self):
            return "/example"

        def documentation(self):
            return "/example - Documentation from a newly registered strategy."

        def execute(self, context, arguments):
            pass

    context.registry.register(Example())
    run_line(context, "/help")
    assert "Documentation from a newly registered strategy." in capsys.readouterr().out
    run_line(context, "/help pull")
    output = capsys.readouterr().out
    assert "/pull [--job id]" in output and "/example" not in output


def test_help_groups_commands_in_documented_order_and_hides_aliases(context, capsys):
    run_line(context, "/help")
    out = capsys.readouterr().out
    sections = ["Session", "Inspect", "Run", "Sync", "Remote Git"]
    positions = [out.index(f"\n{name}\n") for name in sections]
    assert positions == sorted(positions)
    for visible in ("/help", "/use", "/exit", "/projects", "/status", "/jobs", "/logs", "/run", "/prompts", "/cancel",
                    "/pull", "/commit", "/checkpoint"):
        assert f"  {visible} " in out or f"  {visible}\n" in out
    for hidden in ("/fetch", "/copilot", "/job ", "/cd", "/quit "):
        assert f"  {hidden}" not in out


def test_help_all_lists_deprecated_aliases(context, capsys):
    run_line(context, "/help --all")
    out = capsys.readouterr().out
    assert "Deprecated (removed in 4.0)" in out
    assert "/fetch -> /pull" in out and "/copilot -> /run --agent copilot" in out
    assert "/job -> /logs <id> --follow" in out and "/cd -> /use" in out
    assert "Reserved" not in out


def test_help_for_a_deprecated_name_points_to_the_replacement(context, capsys):
    run_line(context, "/help fetch")
    out = capsys.readouterr().out
    assert "/fetch is deprecated" in out and "use /pull" in out and "/pull [--job id]" in out


def test_completion_offers_only_current_commands(context):
    names = context.registry.visible_names()
    assert "/pull" in names and "/run" in names and "/commit" in names
    assert not {"/fetch", "/copilot", "/job", "/cd", "/quit"} & set(names)


def test_registry_rejects_duplicates_and_dangling_aliases():
    registry = default_registry()
    with pytest.raises(ValueError, match="duplicate"):
        registry.register_alias(Alias("/pull", "/status", "x"))
    with pytest.raises(ValueError, match="unknown command"):
        registry.register_alias(Alias("/old", "/nope", "x"))
    with pytest.raises(ValueError, match="invalid slash command"):
        CommandRegistry(aliases=[Alias("old", "/pull", "x")])


# ----------------------------------------------------------- deprecated aliases
def test_fetch_is_pull_plus_one_deprecation_line(session, capsys):
    run_line(session, "/fetch --dry-run")
    captured = capsys.readouterr()
    assert captured.err.count("/fetch is deprecated; use /pull") == 1
    assert "no pending changes" in captured.out
    run_line(session, "/pull --dry-run")
    assert "deprecated" not in capsys.readouterr().err


def test_copilot_is_run_with_the_copilot_agent(session, repo, monkeypatch, capsys):
    started = []
    monkeypatch.setattr(session.connection, "start_job", lambda agent, request: started.append((agent, request)) or finished_job(repo))
    monkeypatch.setattr(session.connection, "job_logs", lambda job_id, offset: JobLogs(lines=[], next_offset=0, status="completed"))
    monkeypatch.setattr(session.connection, "job", lambda job_id: finished_job(repo))
    run_line(session, '/copilot --prompt "do it" --dry-run')
    captured = capsys.readouterr()
    assert [(agent, request.prompt, request.dry_run) for agent, request in started] == [("copilot", "do it", True)]
    assert captured.err.count("/copilot is deprecated; use /run --agent copilot") == 1


def test_job_is_logs_follow(session, repo, monkeypatch, capsys):
    offsets = []
    monkeypatch.setattr(session.connection, "job_logs", lambda job_id, offset: offsets.append(offset) or JobLogs(
        lines=["hello\n"], next_offset=6, status="completed",
    ))
    monkeypatch.setattr(session.connection, "job", lambda job_id: finished_job(repo))
    run_line(session, f"/job {JOB_ID}")
    captured = capsys.readouterr()
    assert offsets == [0] and "hello" in captured.out
    assert captured.err.count("/job is deprecated; use /logs <id> --follow") == 1


@pytest.mark.parametrize("line", ["/cd", "/cd ../other", '/cd "my app"'])
def test_cd_is_use_and_never_changes_the_session(session, repo, capsys, line):
    if line == "/cd":
        run_line(session, line)
        captured = capsys.readouterr()
        assert "using project" in captured.out
    else:
        with pytest.raises(ConfigurationError, match="unknown project"):
            run_line(session, line)
        captured = capsys.readouterr()
    assert captured.err.count("/cd is deprecated; use /use") == 1
    assert session.project == repo.name and session.local_project == repo


def test_quit_is_a_silent_synonym_of_exit(context, capsys):
    run_line(context, "/quit")
    assert context.running is False
    assert capsys.readouterr().err == ""


def test_status_falls_back_to_ungrouped_output_for_an_older_server(session, repo, monkeypatch, capsys):
    write(repo, "new.txt", "new\n")
    monkeypatch.setattr(session.connection, "detailed_status", lambda **kwargs: None)
    run_line(session, "/status")
    out = capsys.readouterr().out
    assert "new.txt" in out and "in sync" in out
    assert "Untracked:" not in out


# ------------------------------------------------------------ local /commit
def test_commit_is_local_and_needs_a_message_before_anything_else(session, monkeypatch):
    no_network(session, monkeypatch)
    with pytest.raises(ConfigurationError, match="requires a message"):
        run_line(session, "/commit")
    with pytest.raises(ConfigurationError, match="unknown option --bogus"):
        run_line(session, '/commit -m "x" --bogus')


def test_commit_without_a_pull_on_record_says_so_and_stays_local(session, monkeypatch, capsys):
    no_network(session, monkeypatch)
    run_line(session, '/commit -m "x" --yes')
    assert "[local] nothing to commit: no /pull is on record" in capsys.readouterr().out


# ------------------------------------------------------------------------- /use
def test_use_confirms_the_only_project(session, repo, capsys):
    run_line(session, f"/use {repo.name}")
    out = capsys.readouterr().out
    assert "[remote]" in out and repo.name in out and str(repo) in out
    run_line(session, "/use")
    assert repo.name in capsys.readouterr().out


def test_use_rejects_an_unknown_project(session, repo):
    with pytest.raises(ConfigurationError, match=f"unknown project 'other'.*available: {repo.name}"):
        run_line(session, "/use other")
    assert session.project == repo.name


# ------------------------------------------------------------------------- /run
def _stub_job(session, repo, monkeypatch, job):
    started = []
    monkeypatch.setattr(session.connection, "start_job", lambda agent, request: started.append((agent, request)) or job)
    monkeypatch.setattr(session.connection, "job_logs", lambda job_id, offset: JobLogs(
        lines=["working\n"], next_offset=8, status=job.status,
    ))
    monkeypatch.setattr(session.connection, "job", lambda job_id: job)
    return started


@pytest.mark.parametrize("line", [
    '/run "line one\nline two" --model example --timeout 15',
    '/run --prompt "line one\nline two" --model example --timeout 15',
])
def test_run_preserves_quoted_multiline_prompt_and_replays_output(session, repo, monkeypatch, capsys, line):
    started = _stub_job(session, repo, monkeypatch, finished_job(repo))
    run_line(session, line)
    (agent, request), = started
    assert agent == "copilot"
    assert request.prompt == "line one\nline two"
    assert request.model == "example" and request.timeout == 15
    out = capsys.readouterr().out
    assert f"[remote] job {JOB_ID}  agent=copilot  timeout=15s" in out
    assert "working" in out and "[remote] completed" in out


def test_run_expands_a_configured_prompt_template(session, repo, monkeypatch):
    session.prompts = {"implement": "Implement {task} in {area}, then run the tests."}
    started = _stub_job(session, repo, monkeypatch, finished_job(repo))

    run_line(session, "/run @implement task=T001 area='server tests' --agent other-agent")

    assert started[0][0] == "other-agent"
    assert started[0][1].prompt == "Implement T001 in server tests, then run the tests."


@pytest.mark.parametrize("tier", ["standard", "high", "max"])
def test_run_passes_allow_all_and_fusion_tier(session, repo, monkeypatch, tier):
    started = _stub_job(session, repo, monkeypatch, finished_job(repo))
    run_line(session, f'/run "task" --allow-all --model fusion --fusion-tier {tier}')
    request = started[0][1]
    assert request.allow_all is True
    assert request.model == "fusion" and request.fusion_tier == tier


@pytest.mark.parametrize("options", [
    "--model fusion --fusion-tier invalid",
    "--fusion-tier high",
    "--model other --fusion-tier high",
    "--model fusion --fusion-tier",
    "--allow-all --allow-all",
])
def test_run_rejects_invalid_fusion_options(session, options):
    with pytest.raises(ConfigurationError):
        run_line(session, f'/run "task" {options}')


@pytest.mark.parametrize("line, message", [
    ("/run @missing task=T001", "unknown prompt template"),
    ("/run @implement", "needs task"),
    ("/run @implement task=T001 extra=ignored", "no placeholder"),
    ("/run @implement task=T001 task=T002", "duplicate template argument"),
])
def test_run_rejects_invalid_prompt_template_arguments(session, line, message):
    session.prompts = {"implement": "Implement {task}."}
    with pytest.raises(ConfigurationError, match=message):
        run_line(session, line)


def test_run_accepts_a_task_that_starts_with_a_dash_after_double_dash(session, repo, monkeypatch):
    started = _stub_job(session, repo, monkeypatch, finished_job(repo))
    run_line(session, '/run --model m -- "-fix the build"')
    assert started[0][1].prompt == "-fix the build" and started[0][1].model == "m"


def test_run_sends_the_selected_agent_and_reports_changes(session, repo, monkeypatch, capsys):
    job = job_with_changes(repo, ["modified", "modified", "modified", "added", "added"])
    started = _stub_job(session, repo, monkeypatch, job)
    run_line(session, '/run "task" --agent other-agent')
    assert started[0][0] == "other-agent"
    out = capsys.readouterr().out
    assert "[remote] completed · 3 modified, 2 added, 0 deleted · snapshot 9c1e0000" in out
    assert "Next: /pull" in out


@pytest.mark.parametrize("status, code", [("failed", 5), ("timeout", 6), ("cancelled", 7)])
def test_run_exits_with_the_job_outcome(session, repo, monkeypatch, capsys, status, code):
    _stub_job(session, repo, monkeypatch, finished_job(repo, status, error="agent said no"))
    with pytest.raises(typer.Exit) as stop:
        run_line(session, '/run "task"')
    assert stop.value.exit_code == code
    captured = capsys.readouterr()
    assert "agent said no" in captured.err and "[remote]" in captured.err


def test_run_retries_the_same_request_after_a_dropped_connection(session, repo, monkeypatch, capsys):
    attempts = []

    def start(agent, request):
        attempts.append(request.idempotency_key)
        if len(attempts) == 1:
            raise ServerUnavailableError("offline")
        return finished_job(repo)

    monkeypatch.setattr(session.connection, "start_job", start)
    monkeypatch.setattr(session.connection, "job_logs", lambda job_id, offset: JobLogs(lines=[], next_offset=0, status="completed"))
    monkeypatch.setattr(session.connection, "job", lambda job_id: finished_job(repo))
    run_line(session, '/run "task"')
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert "retrying the same request" in capsys.readouterr().err


@pytest.mark.parametrize("line, message", [
    ("/run", "requires a task"),
    ('/run "a" --prompt "b"', "either"),
    ('/run "a" "b"', "takes at most 1 argument"),
    ('/run "a" --agent "../x"', "invalid agent name"),
    ('/run "a" --timeout soon', "invalid /run arguments"),
    ('/run "a" --timeout', "--timeout requires a value"),
    ('/run "a" --dry-run --dry-run', "duplicate option --dry-run"),
    ('/run "a" --nope', "unknown option --nope"),
])
def test_run_argument_errors(session, line, message):
    with pytest.raises(ConfigurationError, match=message):
        run_line(session, line)


# ----------------------------------------------------------- /logs, /jobs, /cancel
def test_logs_follow_reconnects_without_replaying_received_output(session, repo, monkeypatch, capsys):
    """Pins the polling/reconnect contract so the SSE work (R2) cannot regress it."""
    job = finished_job(repo)
    offsets = []

    def logs(job_id, offset):
        offsets.append(offset)
        if len(offsets) == 1:
            return JobLogs(lines=["first\n"], next_offset=1, status="running")
        if len(offsets) == 2:
            raise ServerUnavailableError("offline")
        return JobLogs(lines=["second\n"], next_offset=2, status="completed")

    monkeypatch.setattr(session.connection, "job_logs", logs)
    monkeypatch.setattr(session.connection, "job", lambda job_id: job)
    monkeypatch.setattr("remote_code_assistant.client.commands.jobs.time.sleep", lambda _: None)
    run_line(session, f"/logs {JOB_ID} --follow")
    captured = capsys.readouterr()
    assert offsets == [0, 1, 1]
    assert captured.out.count("first") == captured.out.count("second") == 1
    assert "reconnecting" in captured.err


def test_logs_without_follow_replays_once_and_does_not_wait(session, repo, monkeypatch, capsys):
    offsets = []
    monkeypatch.setattr(session.connection, "job_logs", lambda job_id, offset: offsets.append(offset) or JobLogs(
        lines=["so far\n"], next_offset=7, status="running",
    ))
    run_line(session, f"/logs {JOB_ID}")
    out = capsys.readouterr().out
    assert offsets == [0] and "so far" in out
    assert f"/logs {JOB_ID[:12]} --follow" in out


def test_logs_follow_survives_ctrl_c_with_a_resume_hint(session, monkeypatch, capsys):
    def interrupted(job_id, offset):
        raise KeyboardInterrupt

    monkeypatch.setattr(session.connection, "job_logs", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run_line(session, f"/logs {JOB_ID} --follow")
    assert f"/logs {JOB_ID[:12]} --follow" in capsys.readouterr().err


def test_job_ids_may_be_given_as_a_unique_prefix(session, repo, monkeypatch, capsys):
    other = JobResponse(id="b" * 32, project=repo.name, status="running")
    monkeypatch.setattr(session.connection, "jobs", lambda: JobsResponse(jobs=[finished_job(repo), other]))
    monkeypatch.setattr(session.connection, "job", lambda job_id: finished_job(repo) if job_id == JOB_ID else other)
    run_line(session, "/jobs aaaa")
    assert JOB_ID in capsys.readouterr().out
    with pytest.raises(ConfigurationError, match="no job matches"):
        run_line(session, "/jobs cccc")
    monkeypatch.setattr(session.connection, "jobs", lambda: JobsResponse(jobs=[finished_job(repo), JobResponse(
        id="a" * 31 + "b", project=repo.name, status="running")]))
    with pytest.raises(ConfigurationError, match="matches 2 jobs"):
        run_line(session, "/jobs aaaa")
    with pytest.raises(ConfigurationError, match="requires a job ID"):
        run_line(session, "/logs not-an-id")
    with pytest.raises(ConfigurationError, match="requires a job ID"):
        run_line(session, "/logs")


def test_jobs_lists_id_status_age_agent_and_changed_file_count(session, repo, monkeypatch, capsys):
    job = job_with_changes(repo, ["added", "modified"]).model_copy(update={"created_at": datetime(2026, 1, 1, tzinfo=UTC)})
    monkeypatch.setattr(session.connection, "jobs", lambda: JobsResponse(jobs=[job]))
    run_line(session, "/jobs")
    out = capsys.readouterr().out
    assert "history is cleared when the server restarts" in out
    row = next(line for line in out.splitlines() if JOB_ID[:12] in line)
    assert "completed" in row and "d ago" in row and "copilot" in row and "2 file(s)" in row
    monkeypatch.setattr(session.connection, "jobs", lambda: JobsResponse(jobs=[]))
    run_line(session, "/jobs")
    assert "no jobs" in capsys.readouterr().out


def test_jobs_with_an_id_shows_details(session, repo, monkeypatch, capsys):
    job = job_with_changes(repo, ["added"]).model_copy(update={
        "exit_code": 0, "version": "1.2", "created_at": datetime(2026, 1, 1, tzinfo=UTC),
        "finished_at": datetime(2026, 1, 1, 0, 1, tzinfo=UTC), "error": "boom",
    })
    monkeypatch.setattr(session.connection, "job", lambda job_id: job)
    run_line(session, f"/jobs {JOB_ID}")
    out = capsys.readouterr().out
    for expected in (f"job {JOB_ID}", "completed", "copilot 1.2", "2026-01-01 00:01:00 UTC",
                     "9c1e" + "0" * 28, "1 file(s): 0 modified, 1 added, 0 deleted", "A  f0.txt", "boom"):
        assert expected in out


def test_cancel_reports_the_requested_state(session, repo, monkeypatch, capsys):
    monkeypatch.setattr(session.connection, "cancel_job", lambda job_id: finished_job(repo, "running"))
    run_line(session, f"/cancel {JOB_ID}")
    assert f"[remote] job {JOB_ID[:12]}: running; cancellation requested." in capsys.readouterr().out
    monkeypatch.setattr(session.connection, "cancel_job", lambda job_id: finished_job(repo))
    run_line(session, f"/cancel {JOB_ID}")
    assert "already finished" in capsys.readouterr().out
    with pytest.raises(ConfigurationError, match="requires a job ID"):
        run_line(session, "/cancel")


# ----------------------------------------------------------- session and parsing
def test_projects_lists_the_server_projects(session, repo, capsys):
    run_line(session, "/projects")
    out = capsys.readouterr().out
    assert "[remote] projects:" in out and f"  {repo.name}" in out
    with pytest.raises(ConfigurationError, match="takes no arguments"):
        run_line(session, "/projects extra")


@pytest.mark.parametrize("projects, message", [
    ([], "exposes no project"),
    (["first", "second"], r"exposes 2 projects \(first, second\).*--use NAME"),
])
def test_connection_refuses_to_guess_the_project(context, monkeypatch, projects, message):
    monkeypatch.setattr("remote_code_assistant.client.shell.HttpClient", lambda *args, **kwargs: context.connection)
    monkeypatch.setattr(context.connection, "projects", lambda: ProjectsResponse(projects=projects))
    settings = Settings.model_validate({"client": {"server_url": "http://localhost"}})
    with pytest.raises(ConfigurationError, match=message):
        with open_context(settings):
            pytest.fail("invalid project discovery must not open a session")
    assert context.project is None


def test_connection_automatically_selects_project_name_with_spaces(context, monkeypatch):
    monkeypatch.setattr("remote_code_assistant.client.shell.HttpClient", lambda *args, **kwargs: context.connection)
    monkeypatch.setattr(context.connection, "projects", lambda: ProjectsResponse(projects=["my app"]))
    settings = Settings.model_validate({"client": {"server_url": "http://localhost"}})
    with open_context(settings) as opened:
        assert opened.project == "my app"


@pytest.mark.parametrize("line, message", [
    ('/cd "unterminated', "invalid command arguments"),
    ("/not-a-command", "unknown command '/not-a-command'; type /help"),
    ("/pull --force --skip-conflicts", "mutually exclusive"),
    ("/pull --bogus", "unknown option --bogus for /pull"),
    ("/pull extra", "takes no arguments"),
    ("/pull", "no project discovered"),
    ("/status", "no project discovered"),
    ("/status --bogus", "unknown option --bogus"),
    ("/checkpoint", "requires a message"),
    ('/checkpoint -m "x" -m "y"', "duplicate option --message"),
    ('/checkpoint --message "x" -m "y"', "duplicate option --message"),
    ("/checkpoint -m", "-m requires a value"),
    ("/help a b", "takes at most 1 argument"),
    ("/help nope", "unknown command: /nope"),
    ("/exit now", "takes no arguments"),
])
def test_invalid_commands_fail_explicitly(context, line, message):
    with pytest.raises(ConfigurationError, match=message):
        run_line(context, line)


def test_blank_line_is_ignored(context):
    run_line(context, "   ")


# ------------------------------------------------------------- /info and /doctor
def capabilities_response(*, default_agent="copilot", **agent):
    return CapabilitiesResponse(
        version=__version__, api_version="v1", project="my-app", default_agent=default_agent,
        agents=[AgentCapability(**{
            "name": "copilot", "enabled": True, "available": True, "version": "1.0.114", "runtime": "docker", **agent,
        })],
        limits=LimitsInfo(timeout=1800, max_timeout=3600, max_output_bytes=2097152, max_jobs=1000),
        tls=False, started_at=datetime(2026, 11, 27, 10, 0, tzinfo=UTC),
    )


def old_server(session, monkeypatch):
    def missing(*args, **kwargs):
        raise ServerError("server returned HTTP 404: Not Found")

    monkeypatch.setattr(session.connection, "capabilities", missing)


def test_help_lists_info_and_doctor_under_session(context, capsys):
    run_line(context, "/help")
    out = capsys.readouterr().out
    session_section = out[out.index("\nSession\n"):out.index("\nInspect\n")]
    assert "  /info " in session_section and "  /doctor " in session_section
    assert {"/info", "/doctor"} <= set(context.registry.visible_names())


def test_info_shows_connection_versions_project_agent_and_limits(session, repo, capsys):
    run_line(session, "/info")
    out = capsys.readouterr().out
    dot = output.separator()
    assert "http://testserver   (HTTP - trusted network only)" in out
    assert f"server {__version__}{dot}client {__version__}{dot}API v1" in out
    assert f"{repo.name}  ->  {repo}" in out
    assert f"copilot{dot}disabled on the server" in out  # the test server has no agent
    assert "(job history is cleared when the server restarts)" in out
    assert f"timeout 1800s (max 3600s){dot}output 2.0 MiB{dot}1000 jobs kept" in out


def test_info_describes_a_ready_and_a_broken_agent(session, monkeypatch, capsys):
    dot = output.separator()
    for agent, expected in (
        ({}, f"copilot 1.0.114 (docker){dot}ready"),
        ({"available": False, "version": None, "reason": "Docker is not running"},
         f"copilot (docker){dot}not ready: Docker is not running"),
        ({"available": False, "missing_flags": ["--stream"], "reason": "lacks options"},
         "missing options --stream"),
    ):
        monkeypatch.setattr(session.connection, "capabilities", lambda agent=agent: capabilities_response(**agent))
        run_line(session, "/info")
        assert expected in capsys.readouterr().out


def test_info_copes_with_a_server_that_does_not_report_capabilities(session, monkeypatch, capsys):
    old_server(session, monkeypatch)
    run_line(session, "/info")
    out = capsys.readouterr().out
    assert "unknown (this server does not report its agents)" in out
    assert "Limits" not in out and "Started" not in out
    with pytest.raises(ConfigurationError, match="takes no arguments"):
        run_line(session, "/info now")


def test_doctor_prints_each_check_with_its_fix_and_a_summary(session, capsys):
    run_line(session, "/doctor")  # warnings only (plain HTTP to a non-loopback name, agent disabled): no exit
    out = capsys.readouterr().out
    ok, warn = output.status_mark("ok"), output.status_mark("warn")
    for title in ("Server reachable", "Token accepted", "Transport security", "Versions compatible",
                  "Project selected", "Local Git working tree", "Local Git", "Agent", "Remote working tree"):
        assert title in out
    assert f"  {ok} Server reachable" in out and f"  {warn} Transport security" in out
    assert out.count("Fix:") == 2
    assert f"7 ok{output.separator()}2 warning(s)" in out
    assert "Server started 2" in out and "job history is cleared when it restarts" in out


def test_doctor_json_writes_only_the_document_to_stdout(session, capsys):
    run_line(session, "/doctor --json")
    captured = capsys.readouterr()
    document = json.loads(captured.out)
    assert document["ok"] is True and document["server"]["url"] == "http://testserver"
    assert [check["id"] for check in document["checks"]][:4] == ["server", "token", "project", "tls"]
    assert captured.err == ""


def test_doctor_exits_1_when_a_check_fails(session, tmp_path, capsys):
    session.local_project = tmp_path  # not a Git clone
    with pytest.raises(typer.Exit) as stopped:
        run_line(session, "/doctor")
    assert stopped.value.exit_code == 1
    out = capsys.readouterr().out
    assert f"{output.status_mark('fail')} Local Git working tree" in out
    assert "Fix: cd into your local clone" in out and "1 failed" in out
    with pytest.raises(typer.Exit):
        run_line(session, "/doctor --json")  # the same exit code in JSON mode
    assert json.loads(capsys.readouterr().out)["ok"] is False


def test_doctor_rejects_unknown_options(session):
    with pytest.raises(ConfigurationError, match="unknown option --bogus for /doctor"):
        run_line(session, "/doctor --bogus")


# ----------------------------------------------------------- /run default agent
@pytest.fixture
def started(session, repo, monkeypatch):
    calls = []
    monkeypatch.setattr(session.connection, "start_job", lambda agent, request: calls.append(agent) or finished_job(repo))
    monkeypatch.setattr(session.connection, "job_logs", lambda job_id, offset: JobLogs(lines=[], next_offset=0, status="completed"))
    monkeypatch.setattr(session.connection, "job", lambda job_id: finished_job(repo))
    return calls


def test_run_without_an_agent_uses_the_servers_default(session, started, monkeypatch):
    asked = []
    monkeypatch.setattr(
        session.connection, "capabilities",
        lambda: asked.append(1) or capabilities_response(default_agent="claude"),
    )
    run_line(session, '/run "one"')
    run_line(session, '/run "two"')
    assert started == ["claude", "claude"]
    assert len(asked) == 1  # remembered for the session


def test_run_with_an_explicit_agent_does_not_ask_the_server(session, started, monkeypatch):
    no_network(session, monkeypatch)
    run_line(session, '/run --agent other "task"')
    assert started == ["other"]


def test_run_falls_back_to_copilot_on_a_server_without_capabilities(session, started, monkeypatch):
    old_server(session, monkeypatch)
    run_line(session, '/run "task"')
    assert started == ["copilot"]


def test_run_stops_when_the_server_cannot_be_reached_for_its_default(session, started, monkeypatch):
    def unreachable(*args, **kwargs):
        raise ServerUnavailableError("cannot reach server")

    monkeypatch.setattr(session.connection, "capabilities", unreachable)
    with pytest.raises(ServerUnavailableError):
        run_line(session, '/run "task"')
    assert started == []
