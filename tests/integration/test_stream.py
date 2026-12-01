"""Live job output over Server-Sent Events, with polling as the fallback."""

import json
import time

import pytest
from conftest import TOKEN, FakeAgent, make_service
from fastapi.testclient import TestClient

from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient, StreamEvent, parse_events
from remote_code_assistant.config import CopilotSettings
from remote_code_assistant.domain.exceptions import AuthenticationError, ServerNotFoundError, ServerUnavailableError
from remote_code_assistant.models import ClientMetadata, JobLogs
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.stream import HEARTBEAT_SECONDS, KEEPALIVE, event, job_events

AUTH = {"Authorization": f"Bearer {TOKEN}"}
FINAL = {"completed", "failed", "timeout", "cancelled"}


def start_job(api, repo, key="k"):
    response = api.post(
        "/api/v1/agents/copilot/execute", headers=AUTH,
        json={"project": repo.name, "prompt": "go", "idempotency_key": key},
    )
    assert response.status_code == 202
    return response.json()["id"]


def wait_final(api, job_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if api.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()["status"] in FINAL:
            return
        time.sleep(0.05)
    pytest.fail("job did not finish")


@pytest.fixture
def served(repo):
    service = make_service(repo)
    manager = JobManager(service, FakeAgent(repo), CopilotSettings(enabled=True), "REDACTED")
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        yield api, repo


def sse(response):
    return list(parse_events(response.iter_lines()))


# ---------------------------------------------------------------- framing
def test_event_frames_carry_the_offset_as_the_id():
    frame = event("log", 12, {"text": "héllo\n", "next_offset": 12})
    assert frame.startswith("id: 12\nevent: log\ndata: ") and frame.endswith("\n\n")
    assert json.loads(frame.splitlines()[2].removeprefix("data: ")) == {"text": "héllo\n", "next_offset": 12}


def test_job_events_stream_new_output_then_end_and_send_keepalives():
    clock = iter(range(0, 1000, 4))  # advances 4s per reading
    batches = iter([
        JobLogs(lines=[], next_offset=0, status="running"),
        JobLogs(lines=["a\n"], next_offset=2, status="running"),
        JobLogs(lines=[], next_offset=2, status="running"),
        JobLogs(lines=["b\n"], next_offset=4, status="completed"),
    ])
    asked = []

    def read(offset):
        asked.append(offset)
        batch = next(batches)
        return batch

    frames = list(job_events(read, 0, poll=0, heartbeat=HEARTBEAT_SECONDS / 5, clock=lambda: next(clock),
                             sleep=lambda _: None))
    assert KEEPALIVE in frames
    kinds = [f.split("\n")[1] for f in frames if f != KEEPALIVE]
    assert kinds == ["event: log", "event: log", "event: end"]
    assert asked[:2] == [0, 0] and asked[2:] == [2, 2]
    assert frames[-1].startswith("id: 4\nevent: end") and '"completed"' in frames[-1]


# ---------------------------------------------------------------- the route
def test_stream_delivers_the_whole_log_and_ends_with_the_status(served):
    api, repo = served
    job_id = start_job(api, repo)
    with api.stream("GET", f"/api/v1/jobs/{job_id}/stream", headers=AUTH) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.headers["cache-control"] == "no-cache"
        events = sse(response)
    assert events[-1].name == "end" and events[-1].data["status"] == "completed"
    streamed = "".join(e.data["text"] for e in events if e.name == "log")
    polled = "".join(api.get(f"/api/v1/jobs/{job_id}/logs", headers=AUTH).json()["lines"])
    assert streamed == polled and "[REDACTED]" in streamed
    assert events[-1].data["next_offset"] == len(polled)


def test_stream_resumes_from_last_event_id_or_offset(served):
    api, repo = served
    job_id = start_job(api, repo)
    wait_final(api, job_id)
    full = "".join(api.get(f"/api/v1/jobs/{job_id}/logs", headers=AUTH).json()["lines"])
    with api.stream("GET", f"/api/v1/jobs/{job_id}/stream", headers={**AUTH, "Last-Event-ID": "3"}) as response:
        from_header = "".join(e.data["text"] for e in sse(response) if e.name == "log")
    with api.stream("GET", f"/api/v1/jobs/{job_id}/stream", headers=AUTH, params={"offset": 3}) as response:
        from_query = "".join(e.data["text"] for e in sse(response) if e.name == "log")
    assert from_header == from_query == full[3:]
    with api.stream("GET", f"/api/v1/jobs/{job_id}/stream", headers={**AUTH, "Last-Event-ID": str(len(full))}) as r:
        events = sse(r)
    assert [e.name for e in events] == ["end"]


def test_stream_errors_are_http_errors_not_broken_streams(served):
    api, repo = served
    job_id = start_job(api, repo)
    wait_final(api, job_id)
    url = f"/api/v1/jobs/{job_id}/stream"
    assert api.get(url).status_code == 401
    assert api.get("/api/v1/jobs/" + "f" * 32 + "/stream", headers=AUTH).status_code == 404
    assert api.get(url, headers={**AUTH, "Last-Event-ID": "99999"}).status_code == 400
    assert api.get(url, headers={**AUTH, "Last-Event-ID": "abc"}).status_code == 400
    assert api.get(url, headers=AUTH, params={"offset": -1}).status_code == 422


def test_stream_is_unavailable_when_the_agent_is_disabled(repo):
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        assert api.get("/api/v1/jobs/" + "a" * 32 + "/stream", headers=AUTH).status_code == 503


# ---------------------------------------------------------------- the client
def test_parse_events_ignores_comments_and_joins_data_lines():
    lines = [": keepalive", "", "event: log", "id: 3", 'data: {"text":"x",', 'data: "next_offset":1}', "", "event: end",
             'data: {"status":"completed"}', ""]
    assert list(parse_events(lines)) == [
        StreamEvent("log", {"text": "x", "next_offset": 1}), StreamEvent("end", {"status": "completed"}),
    ]


def test_client_maps_stream_errors_to_the_usual_exceptions(served):
    api, repo = served
    connection = HttpClient("http://testserver", TOKEN, http_client=api)
    with pytest.raises(ServerNotFoundError):
        list(connection.stream_job("e" * 32))
    bad = HttpClient("http://testserver", "wrong-token-0123456789", http_client=TestClient(api.app))
    with pytest.raises(AuthenticationError):
        list(bad.stream_job("e" * 32))


@pytest.fixture
def session(served):
    api, repo = served
    connection = HttpClient("http://testserver", TOKEN, metadata=ClientMetadata(project=repo.name), http_client=api)
    return CommandContext(connection, repo, default_registry())


def test_run_follows_the_job_over_the_stream_without_polling(session, monkeypatch, capsys):
    def no_polling(*args, **kwargs):
        pytest.fail("the live stream must replace polling")

    monkeypatch.setattr(session.connection, "job_logs", no_polling)
    session.registry.dispatch('/run "make changes"', session)
    out = capsys.readouterr().out
    assert "[REDACTED]" in out and "completed" in out and "snapshot" in out


def test_poll_flag_keeps_the_old_behaviour(session, monkeypatch, capsys):
    def no_stream(*args, **kwargs):
        pytest.fail("--poll must not open a stream")

    monkeypatch.setattr(session.connection, "stream_job", no_stream)
    session.registry.dispatch('/run "make changes" --poll', session)
    assert "completed" in capsys.readouterr().out


def test_follow_falls_back_to_polling_when_the_server_has_no_stream(session, monkeypatch, capsys):
    def missing(job_id, offset=0):
        raise ServerNotFoundError("server returned HTTP 404: Not Found")
        yield  # pragma: no cover

    monkeypatch.setattr(session.connection, "stream_job", missing)
    monkeypatch.setattr("remote_code_assistant.client.commands.jobs.time.sleep", lambda _: None)
    session.registry.dispatch('/run "make changes"', session)
    assert "[REDACTED]" in capsys.readouterr().out


def test_follow_resumes_a_dropped_stream_from_the_last_offset(session, monkeypatch, capsys):
    offsets = []

    def flaky(job_id, offset=0):
        offsets.append(offset)
        if len(offsets) == 1:
            yield StreamEvent("log", {"text": "first\n", "next_offset": 6})
            raise ServerUnavailableError("connection lost")
        yield StreamEvent("log", {"text": "second\n", "next_offset": 13})
        yield StreamEvent("end", {"status": "completed", "next_offset": 13})

    monkeypatch.setattr(session.connection, "stream_job", flaky)
    monkeypatch.setattr("remote_code_assistant.client.commands.jobs.time.sleep", lambda _: None)
    job_id = "a" * 32
    monkeypatch.setattr(session.connection, "job", lambda _: type(
        "J", (), {"status": "completed", "changes": None, "change_id": None, "error": None})())
    session.registry.dispatch(f"/logs {job_id} --follow", session)
    captured = capsys.readouterr()
    assert offsets == [0, 6]
    assert captured.out.count("first") == captured.out.count("second") == 1
    assert "reconnecting" in captured.err


def test_authentication_failure_while_streaming_is_not_retried(session, monkeypatch):
    def denied(job_id, offset=0):
        raise AuthenticationError("server rejected the token")
        yield  # pragma: no cover

    monkeypatch.setattr(session.connection, "stream_job", denied)
    with pytest.raises(AuthenticationError):
        session.registry.dispatch(f"/logs {'a' * 32} --follow", session)


def test_poll_requires_follow(session):
    from remote_code_assistant.domain.exceptions import ConfigurationError

    with pytest.raises(ConfigurationError):
        session.registry.dispatch(f"/logs {'a' * 32} --poll", session)
