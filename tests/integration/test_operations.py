"""R4 (3.3): durable jobs, audit log, scoped tokens, rate limiting, notifications."""

import hashlib
import json
import time
from datetime import UTC, datetime

import pytest
from conftest import TOKEN, FakeAgent, copilot_agent_config, make_service
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from remote_code_assistant.cli.main import app as cli
from remote_code_assistant.config import NotificationSettings, load_settings
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import AgentRequest, JobResponse
from remote_code_assistant.security import tokens
from remote_code_assistant.security.ratelimit import RateLimiter
from remote_code_assistant.server import notify
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.audit import AuditLog
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.server.notify import Notifier
from remote_code_assistant.server.operations import build_operations
from remote_code_assistant.server.store import INTERRUPTED, JobStore, StoredJob

AUTH = {"Authorization": f"Bearer {TOKEN}"}
runner = CliRunner()


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


def wait_done(manager, job_id):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        job = manager.get(job_id)
        if job.status in {"completed", "failed", "cancelled", "timeout"}:
            return job
        time.sleep(0.05)
    pytest.fail("job did not finish")


def request(repo, key="k1", prompt="secret prompt text"):
    return {"project": repo.name, "prompt": prompt, "idempotency_key": key}


def make_store(tmp_path, **kwargs):
    return JobStore(tmp_path / "state", **{"retention_days": 30, "max_jobs": 100, **kwargs})


# ------------------------------------------------------------------ scoped tokens
def test_scopes_gate_each_route_and_the_single_token_keeps_every_scope(repo, tmp_path):
    path = tmp_path / "tokens.json"
    reader = tokens.create_token(path, "reader", "read")
    runner_token = tokens.create_token(path, "runner", "run")
    committer = tokens.create_token(path, "committer", "checkpoint")
    manager = JobManager(make_service(repo), FakeAgent(repo), copilot_agent_config(enabled=True), "REDACTED")
    store = tokens.TokenStore(TOKEN, path)
    commit_body = {"project": repo.name, "message": "m", "files": [{"path": "x", "operation": "add"}]}
    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager, tokens=store)) as api:
        assert api.get("/api/v1/status", headers=bearer(reader)).status_code == 200
        assert api.get("/api/v1/status", headers=bearer(runner_token)).status_code == 403
        assert api.get("/api/v1/jobs", headers=bearer(committer)).status_code == 403
        execute = "/api/v1/agents/copilot/execute"
        assert api.post(execute, headers=bearer(reader), json=request(repo)).status_code == 403
        assert api.post("/api/v1/jobs/x/cancel", headers=bearer(reader)).status_code == 403
        assert api.post("/api/v1/checkpoint", headers=bearer(runner_token), json=commit_body).status_code == 403
        assert api.post("/api/v1/commit", headers=bearer(reader), json=commit_body).status_code == 404
        denied = api.post(execute, headers=bearer(reader), json=request(repo))
        assert "'run' scope" in denied.json()["detail"]
        assert api.post(execute, headers=bearer(runner_token), json=request(repo, "a")).status_code == 202
        # a scoped token that passes the scope check reaches the route's own validation
        assert api.post("/api/v1/checkpoint", headers=bearer(committer), json=commit_body).status_code != 403
        assert api.get("/api/v1/status", headers=bearer("nope-" * 5)).status_code == 401
        assert api.get("/api/v1/status", headers=AUTH).status_code == 200
        assert api.get("/health").status_code == 200


def test_capabilities_report_the_callers_token_and_scopes(repo, tmp_path):
    path = tmp_path / "tokens.json"
    secret = tokens.create_token(path, "laptop", "read,run")
    with TestClient(create_app(make_service(repo), TOKEN, tokens=tokens.TokenStore(TOKEN, path))) as api:
        body = api.get("/api/v1/capabilities", headers=bearer(secret)).json()
        assert body["token_name"] == "laptop" and body["scopes"] == ["read", "run"]
        assert api.get("/api/v1/capabilities", headers=AUTH).json()["scopes"] == ["read", "run", "checkpoint"]


def test_token_changes_apply_without_restart_and_secrets_are_stored_hashed(repo, tmp_path):
    path = tmp_path / "tokens.json"
    first = tokens.create_token(path, "ci", "read")
    assert first not in path.read_text()
    now = [0.0]
    store = tokens.TokenStore(None, path, clock=lambda: now[0])
    with TestClient(create_app(make_service(repo), None, tokens=store)) as api:
        assert api.get("/api/v1/status", headers=bearer(first)).status_code == 200
        replacement = tokens.rotate_token(path, "ci")
        now[0] += 5
        assert api.get("/api/v1/status", headers=bearer(first)).status_code == 401
        assert api.get("/api/v1/status", headers=bearer(replacement)).status_code == 200
        tokens.revoke_token(path, "ci")
        now[0] += 5
        assert api.get("/api/v1/status", headers=bearer(replacement)).status_code == 401


def test_a_broken_token_file_keeps_the_last_good_tokens_and_a_broken_start_fails(tmp_path):
    path = tmp_path / "tokens.json"
    secret = tokens.create_token(path, "ci", "read")
    now = [0.0]
    store = tokens.TokenStore(None, path, clock=lambda: now[0])
    path.write_text("{ not json")
    now[0] += 5
    assert store.authenticate(secret) is not None
    with pytest.raises(ConfigurationError):
        tokens.TokenStore(None, path)


@pytest.mark.parametrize("scopes", ["", "admin", "read,write"])
def test_invalid_scopes_and_duplicate_names_are_rejected(tmp_path, scopes):
    with pytest.raises(ConfigurationError):
        tokens.create_token(tmp_path / "t.json", "x", scopes)
    tokens.create_token(tmp_path / "t.json", "x", "read")
    with pytest.raises(ConfigurationError):
        tokens.create_token(tmp_path / "t.json", "x", "read")


def test_token_cli_creates_lists_rotates_and_revokes(tmp_path):
    file = str(tmp_path / "t.json")
    created = runner.invoke(cli, ["token", "create", "laptop", "--scopes", "read,run", "--file", file])
    assert created.exit_code == 0, created.output
    secret = next(line.strip() for line in created.output.splitlines() if len(line.strip()) == 43)
    listed = runner.invoke(cli, ["token", "list", "--file", file])
    assert "laptop" in listed.output and "read,run" in listed.output and secret not in listed.output
    rotated = runner.invoke(cli, ["token", "rotate", "laptop", "--file", file])
    assert rotated.exit_code == 0 and secret not in rotated.output
    assert runner.invoke(cli, ["token", "revoke", "laptop", "--file", file]).exit_code == 0
    assert runner.invoke(cli, ["token", "revoke", "laptop", "--file", file]).exit_code != 0


# ------------------------------------------------------------------ rate limiting
def test_rate_limit_applies_per_token_and_reports_retry_after(repo):
    with TestClient(create_app(make_service(repo), TOKEN, rate_limit_per_minute=3)) as api:
        assert [api.get("/api/v1/status", headers=AUTH).status_code for _ in range(3)] == [200] * 3
        limited = api.get("/api/v1/status", headers=AUTH)
        assert limited.status_code == 429 and int(limited.headers["Retry-After"]) >= 1
        assert api.get("/health").status_code == 200  # liveness is never limited


def test_repeated_bad_tokens_lock_the_client_out(repo):
    with TestClient(create_app(make_service(repo), TOKEN, rate_limit_per_minute=100)) as api:
        codes = [api.get("/api/v1/status", headers=bearer("wrong-token-" * 3)).status_code for _ in range(12)]
        assert codes[:10] == [401] * 10 and codes[10:] == [429, 429]
        assert api.get("/api/v1/status", headers=AUTH).status_code == 429


def test_sliding_window_forgets_old_events():
    now = [0.0]
    limiter = RateLimiter(2, 60, clock=lambda: now[0])
    assert limiter.check("a") is None and limiter.check("a") is None
    assert limiter.check("a") == pytest.approx(60)
    assert limiter.check("b") is None
    now[0] = 61
    assert limiter.check("a") is None
    assert RateLimiter(0).check("a") is None


# ------------------------------------------------------------------ audit log
def test_audit_log_records_who_and_what_but_no_content(repo, tmp_path):
    path = tmp_path / "audit.jsonl"
    secret = tokens.create_token(tmp_path / "t.json", "laptop", "read")
    store = tokens.TokenStore(TOKEN, tmp_path / "t.json")
    with TestClient(create_app(make_service(repo), TOKEN, tokens=store, audit=AuditLog(path))) as api:
        api.get("/api/v1/status?include_untracked=false", headers=bearer(secret))
        api.post("/api/v1/agents/copilot/execute", headers=bearer(secret), json=request(repo, prompt="TOPSECRET"))
        api.get("/api/v1/status", headers=bearer("bad-token-" * 4))
        api.get("/health")
    text = path.read_text()
    entries = [json.loads(line) for line in text.splitlines()]
    assert [(e["actor"], e["method"], e["path"], e["status"]) for e in entries] == [
        ("laptop", "GET", "/api/v1/status", 200),
        ("laptop", "POST", "/api/v1/agents/copilot/execute", 403),
        ("-", "GET", "/api/v1/status", 401),
    ]
    assert all(e["ts"] and "client" in e for e in entries)
    for forbidden in ("TOPSECRET", secret, TOKEN, "include_untracked", "bad-token"):
        assert forbidden not in text


def test_audit_log_rotates_at_its_size_limit(tmp_path):
    audit = AuditLog(tmp_path / "audit.jsonl", max_bytes=200)
    for index in range(10):
        audit.record(actor="a", path=f"/api/v1/{index}", status=200)
    assert (tmp_path / "audit.jsonl.1").is_file()
    assert (tmp_path / "audit.jsonl").stat().st_size < 400


# ------------------------------------------------------------------ durable jobs
def run_job(repo, store, key="k1", agent=None, **kwargs):
    manager = JobManager(
        make_service(repo), agent or FakeAgent(repo), copilot_agent_config(enabled=True), "REDACTED", store=store, **kwargs,
    )
    job = manager.create(AgentRequest(**request(repo, key)))
    return manager, wait_done(manager, job.id)


def test_jobs_logs_and_idempotency_survive_a_restart(repo, tmp_path):
    store = make_store(tmp_path)
    manager, finished = run_job(repo, store)
    output = "".join(manager.logs(finished.id, 0).lines)
    assert "[REDACTED]" in output
    manager.shutdown()

    reborn = JobManager(
        make_service(repo), FakeAgent(repo), copilot_agent_config(enabled=True), "REDACTED", store=make_store(tmp_path),
    )
    assert reborn.persistent
    [restored] = reborn.list()
    assert restored.id == finished.id and restored.status == "completed" and restored.exit_code == 0
    assert "".join(reborn.logs(finished.id, 0).lines) == output
    assert "".join(reborn.logs(finished.id, 5).lines) == output[5:]
    # the same idempotency key is recognised; a different request under it is still refused
    assert reborn.create(AgentRequest(**request(repo))).id == finished.id
    with pytest.raises(ValueError, match="idempotency"):
        reborn.create(AgentRequest(**request(repo, prompt="another")))
    with pytest.raises(LookupError, match="restart"):
        reborn.changes(finished.id)


def test_copilot_idempotency_from_34_replays_after_upgrade(repo, tmp_path):
    body = AgentRequest(**request(repo))
    legacy_digest = hashlib.sha256(body.model_dump_json(exclude={"agent"}).encode("utf-8")).hexdigest()
    store = make_store(tmp_path)
    old_job = JobResponse(
        id="a" * 32, project=repo.name, status="completed", created_at=datetime.now(UTC),
    )
    store.save(StoredJob(old_job, body.idempotency_key, legacy_digest))
    agent = FakeAgent(repo)
    manager = JobManager(make_service(repo), agent, copilot_agent_config(enabled=True), "REDACTED", store=store)
    try:
        assert manager.create(body).id == old_job.id
        assert agent.calls == 0
    finally:
        manager.shutdown()


def test_nothing_secret_is_persisted(repo, tmp_path):
    store = make_store(tmp_path)
    run_job(repo, store)
    store.close()
    stored = "\n".join(p.read_text() for p in (tmp_path / "state").rglob("*") if p.is_file())
    assert "secret prompt text" not in stored
    assert "agent output" not in stored  # file contents stay out of the history


def test_a_job_running_when_the_server_died_is_reported_failed(repo, tmp_path):
    store = make_store(tmp_path)
    from datetime import UTC, datetime
    running = JobResponse(id="a" * 32, project=repo.name, status="running", created_at=datetime.now(UTC))
    store.save(StoredJob(running, "key", "digest"))
    store.append_log(running.id, "partial output")
    store.close()
    jobs = JobManager(
        make_service(repo), FakeAgent(repo), copilot_agent_config(enabled=True), "REDACTED", store=make_store(tmp_path),
    )
    job = jobs.get(running.id)
    assert job.status == "failed" and job.error == INTERRUPTED and job.finished_at
    output = "".join(jobs.logs(running.id, 0).lines)
    assert output.startswith("partial output") and INTERRUPTED in output
    jobs.shutdown()
    # and a torn last line from a crash does not stop the server from starting
    with open(tmp_path / "state" / "jobs.jsonl", "a", encoding="utf-8") as stream:
        stream.write('{"response": {"id": ')
    assert [j.response.id for j in make_store(tmp_path).load()] == [running.id]


def test_retention_drops_old_and_excess_jobs_with_their_output(repo, tmp_path):
    from datetime import UTC, datetime, timedelta
    store = make_store(tmp_path, retention_days=10, max_jobs=2)
    now = datetime.now(UTC)
    for name, age in (("old", 30), ("a", 3), ("b", 2), ("c", 1)):
        response = JobResponse(
            id=name * 32 if len(name) == 1 else name, project="p", status="completed",
            created_at=now - timedelta(days=age),
        )
        store.save(StoredJob(response, name, name))
        store.append_log(response.id, name)
    store.close()
    kept = make_store(tmp_path, retention_days=10, max_jobs=2).load()
    assert [job.idempotency_key for job in kept] == ["b", "c"]
    assert sorted(p.stem for p in (tmp_path / "state" / "logs").glob("*.log")) == ["b" * 32, "c" * 32]
    assert len((tmp_path / "state" / "jobs.jsonl").read_text().splitlines()) == 2


def test_a_full_history_makes_room_when_jobs_are_persisted(repo, tmp_path):
    manager = JobManager(
        make_service(repo), FakeAgent(repo), copilot_agent_config(enabled=True, max_jobs=1), "REDACTED",
        store=make_store(tmp_path),
    )
    first = wait_done(manager, manager.create(AgentRequest(**request(repo, "one"))).id)
    second = wait_done(manager, manager.create(AgentRequest(**request(repo, "two"))).id)
    assert [job.id for job in manager.list()] == [second.id] and first.id != second.id


def test_persistence_can_be_switched_off_and_state_must_stay_out_of_the_project(repo, tmp_path):
    settings = load_settings(overrides={"server": {"persist": False, "audit_log": False}})
    operations = build_operations(settings, repo, TOKEN)
    assert operations.store is None and operations.audit is None and operations.state_dir is None
    inside = load_settings(overrides={"server": {"state_dir": repo / ".rca-state"}})
    with pytest.raises(ConfigurationError, match="outside"):
        build_operations(inside, repo, TOKEN)
    outside = load_settings(overrides={"server": {"state_dir": tmp_path / "state"}})
    assert build_operations(outside, repo, TOKEN).store is not None


def test_capabilities_tell_clients_whether_history_persists(repo, tmp_path):
    manager = JobManager(
        make_service(repo), FakeAgent(repo), copilot_agent_config(enabled=True), "REDACTED", store=make_store(tmp_path),
    )
    with TestClient(create_app(make_service(repo), TOKEN, jobs=manager)) as api:
        body = api.get("/api/v1/capabilities", headers=AUTH).json()
        assert body["persistent_jobs"] is True and body["retention_days"] == 30
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        assert api.get("/api/v1/capabilities", headers=AUTH).json()["persistent_jobs"] is False


# ------------------------------------------------------------------ notifications
def test_webhook_and_ntfy_announce_the_outcome_without_content(repo, tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(notify, "_post", lambda url, body, headers, timeout: sent.append((url, body, headers)))
    settings = NotificationSettings(webhook_url="https://hooks.example/x", ntfy_url="https://ntfy.example/topic")
    notifier = Notifier(settings, "my-app")
    _, finished = run_job(repo, make_store(tmp_path), notifier=notifier)
    deadline = time.monotonic() + 5
    while len(sent) < 2 and time.monotonic() < deadline:
        time.sleep(0.05)
    by_url = {url: (body, headers) for url, body, headers in sent}
    payload = json.loads(by_url["https://hooks.example/x"][0])
    assert payload["event"] == "job.finished" and payload["job_id"] == finished.id
    assert payload["status"] == "completed" and payload["files_changed"] == 1
    body, headers = by_url["https://ntfy.example/topic"]
    assert b"completed" in body and headers["Title"].startswith("RCA my-app")
    assert "secret prompt text" not in json.dumps(payload) + body.decode()


def test_a_failing_notification_never_breaks_the_job_or_leaks_the_url(repo, tmp_path, monkeypatch, caplog):
    def boom(url, body, headers, timeout):
        raise OSError(f"cannot reach {url}")

    monkeypatch.setattr(notify, "_post", boom)
    notifier = Notifier(NotificationSettings(ntfy_url="https://ntfy.example/very-secret-topic"), "p")
    with caplog.at_level("WARNING"):
        _, finished = run_job(repo, make_store(tmp_path), notifier=notifier)
        time.sleep(0.3)
    assert finished.status == "completed"
    assert "very-secret-topic" not in caplog.text


def test_notification_urls_must_be_http():
    with pytest.raises(ValueError):
        NotificationSettings(webhook_url="file:///etc/passwd")
