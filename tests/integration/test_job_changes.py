"""GET /api/v1/jobs/{id}/changes and the job-scoped pull (/pull --job) that uses it."""

import subprocess
import sys
import time

import pytest
from conftest import TOKEN, FakeAgent, copilot_agent_config, git, make_service, tree_snapshot, write
from fastapi.testclient import TestClient

from remote_code_assistant.client.commands import default_registry
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerNotFoundError
from remote_code_assistant.server import jobs as jobs_module
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.jobs import JobManager
from remote_code_assistant.sync.service import PullService

AUTH = {"Authorization": f"Bearer {TOKEN}"}
FINAL = {"completed", "failed", "timeout", "cancelled"}
UNKNOWN_JOB = "a" * 32


class WritingAgent(FakeAgent):
    """Writes the file named by the prompt, so that each job changes a file of its own."""

    def start(self, job_id, arguments, token, stop):
        self.calls += 1
        name = arguments[0]
        code = (
            "import pathlib,sys; "
            f"pathlib.Path({str(self.repo / name)!r}).write_text('written by the job\\n'); "
            f"print({token!r}, flush=True)"
        )
        self.process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        return self.process


def wait_final(api, job_id):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if api.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()["status"] in FINAL:
            return
        time.sleep(0.05)
    pytest.fail("job did not finish")


def post_job(api, repo, prompt, key=None, **extra):
    response = api.post(
        "/api/v1/agents/copilot/execute", headers=AUTH,
        json={"project": repo.name, "prompt": prompt, "idempotency_key": key or f"key-{prompt}-{time.time_ns()}",
              **extra},
    )
    assert response.status_code == 202, response.text
    return response.json()["id"]


def run_job(api, repo, prompt, key=None, **extra):
    job_id = post_job(api, repo, prompt, key, **extra)
    wait_final(api, job_id)
    return job_id


@pytest.fixture
def served(repo):
    service = make_service(repo)
    manager = JobManager(service, WritingAgent(repo), copilot_agent_config(enabled=True), "REDACTED")
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        yield api, repo


# ------------------------------------------------------------------ server endpoint
def test_job_changes_require_the_token(served):
    api, _ = served
    assert api.get(f"/api/v1/jobs/{UNKNOWN_JOB}/changes").status_code == 401


def test_job_changes_of_an_unknown_job_are_404(served):
    api, _ = served
    response = api.get(f"/api/v1/jobs/{UNKNOWN_JOB}/changes", headers=AUTH)
    assert response.status_code == 404
    assert response.json()["detail"] == "job not found"


def test_changes_of_a_running_job_are_refused_until_it_finishes(repo):
    service = make_service(repo)
    manager = JobManager(service, FakeAgent(repo, delay=30), copilot_agent_config(enabled=True), "REDACTED")
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        job_id = post_job(api, repo, "go", "running-key")
        response = api.get(f"/api/v1/jobs/{job_id}/changes", headers=AUTH)
        assert response.status_code == 409
        assert "has not finished" in response.json()["detail"]
        api.post(f"/api/v1/jobs/{job_id}/cancel", headers=AUTH)
        wait_final(api, job_id)


def test_a_dry_run_job_has_no_changes_to_give(served):
    api, repo = served
    job_id = run_job(api, repo, "plan only", dry_run=True)
    response = api.get(f"/api/v1/jobs/{job_id}/changes", headers=AUTH)
    assert response.status_code == 409
    assert "produced no snapshot" in response.json()["detail"]


def test_job_changes_hold_only_what_that_job_changed(served):
    api, repo = served
    write(repo, "user-draft.txt", "my own work, before the job\n")  # already differs from HEAD
    job_id = run_job(api, repo, "job-a.txt")

    response = api.get(f"/api/v1/jobs/{job_id}/changes", headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["repository"]["name"] == repo.name
    assert [item["path"] for item in body["files"]] == ["job-a.txt"]
    assert body["files"][0]["encoding"] == "base64"

    summary = api.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()["changes"]
    assert [item["path"] for item in summary["files"]] == ["job-a.txt"]


def test_job_changes_do_not_include_earlier_edits_to_the_same_file(served):
    api, repo = served
    write(repo, "job-a.txt", "work that predates the job\n")
    job_id = run_job(api, repo, "job-a.txt")

    response = api.get(f"/api/v1/jobs/{job_id}/changes", headers=AUTH)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["files"] == []
    assert [item["path"] for item in body["skipped"]] == ["job-a.txt"]
    assert "cannot isolate" in body["skipped"][0]["reason"]


def test_job_changes_are_unavailable_when_the_pre_job_baseline_cannot_be_captured(repo, monkeypatch):
    service = make_service(repo)
    manager = JobManager(service, WritingAgent(repo), copilot_agent_config(enabled=True), "REDACTED")
    monkeypatch.setattr(manager, "_baseline", lambda: None)
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        job_id = run_job(api, repo, "job-a.txt")

        response = api.get(f"/api/v1/jobs/{job_id}/changes", headers=AUTH)
        assert response.status_code == 409
        assert "could not capture the repository before this job" in response.json()["detail"]
        assert api.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()["changes"] is None


def test_a_job_that_rewrites_identical_content_has_no_changes_of_its_own(served):
    api, repo = served
    run_job(api, repo, "job-a.txt")
    second = run_job(api, repo, "job-a.txt")  # same bytes again: nothing new for this job
    body = api.get(f"/api/v1/jobs/{second}/changes", headers=AUTH).json()
    assert body["files"] == []


def test_only_the_most_recent_jobs_keep_their_changes(served, monkeypatch):
    monkeypatch.setattr(jobs_module, "KEPT_JOB_CHANGES", 2)
    api, repo = served
    first, second, third = (run_job(api, repo, f"job-{name}.txt") for name in "abc")

    forgotten = api.get(f"/api/v1/jobs/{first}/changes", headers=AUTH)
    assert forgotten.status_code == 404
    assert "no longer kept" in forgotten.json()["detail"]
    for job_id, name in ((second, "job-b.txt"), (third, "job-c.txt")):
        body = api.get(f"/api/v1/jobs/{job_id}/changes", headers=AUTH).json()
        assert [item["path"] for item in body["files"]] == [name]


# ------------------------------------------------------------------ client and pull
@pytest.fixture
def remote_served(repo_pair):
    remote, local = repo_pair
    service = make_service(remote)
    manager = JobManager(service, WritingAgent(remote), copilot_agent_config(enabled=True), "REDACTED")
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        client = HttpClient("http://testserver", TOKEN, http_client=api)
        yield api, remote, local, client


def test_pull_job_takes_only_that_jobs_changes_not_later_remote_edits(remote_served):
    api, remote, local, client = remote_served
    job_id = run_job(api, remote, "job-a.txt")
    write(remote, "later.txt", "edited after the job finished\n")  # remote work, not part of the job

    service = PullService(local, client)
    plan = service.prepare(service.fetch(job_id=job_id))
    assert [ev.change.path for ev in plan.evaluations] == ["job-a.txt"]
    service.apply(plan)
    assert (local / "job-a.txt").read_text() == "written by the job\n"
    assert not (local / "later.txt").exists()


def test_pull_job_refuses_a_missing_job_with_the_server_message(remote_served):
    _, _, local, client = remote_served
    with pytest.raises(ServerNotFoundError, match="job not found"):
        PullService(local, client).fetch(job_id=UNKNOWN_JOB)


def test_pull_job_explains_that_a_server_older_than_3_2_cannot_serve_it(remote_served, monkeypatch):
    api, remote, local, client = remote_served
    job_id = run_job(api, remote, "job-a.txt")
    routes = [route for route in api.app.router.routes if not route.path.endswith("/changes")]
    monkeypatch.setattr(api.app.router, "routes", routes)
    with pytest.raises(ServerNotFoundError, match="older than 3.2"):
        PullService(local, client).fetch(job_id=job_id)


def test_pull_job_command_resolves_a_prefix_and_applies_only_that_job(remote_served, capsys):
    api, remote, local, client = remote_served
    job_id = run_job(api, remote, "job-a.txt")
    write(remote, "later.txt", "not for this pull\n")
    context = CommandContext(client, local.parent, default_registry())
    context.connection.metadata.project = remote.name

    context.registry.dispatch(f"/pull --job {job_id[:8]} --yes", context)

    assert (local / "job-a.txt").exists() and not (local / "later.txt").exists()
    assert f"job {job_id[:12]}" in capsys.readouterr().out


def test_pull_job_rejects_no_untracked_before_contacting_the_server(remote_served, monkeypatch):
    _, _, local, client = remote_served
    context = CommandContext(client, local.parent, default_registry())
    context.connection.metadata.project = "my-app"

    def fail(*args, **kwargs):
        pytest.fail("the server must not be contacted for an invalid option combination")

    monkeypatch.setattr(context.connection, "_request", fail)
    with pytest.raises(ConfigurationError, match="no-untracked"):
        context.registry.dispatch(f"/pull --job {UNKNOWN_JOB} --no-untracked", context)


def test_pull_job_of_a_job_with_no_own_changes_plans_nothing(remote_served):
    api, remote, local, client = remote_served
    run_job(api, remote, "job-a.txt")
    before = tree_snapshot(local)
    second = run_job(api, remote, "job-a.txt")  # identical bytes: no change of its own
    service = PullService(local, client)
    plan = service.prepare(service.fetch(job_id=second))
    assert plan.evaluations == []
    assert tree_snapshot(local) == before
    assert git(local, "status", "--porcelain") == ""


# ------------------------------------------------------------------ review loop
def test_review_loop_job_to_branch_to_local_commit(repo_pair, capsys):
    """run -> review on a branch -> commit locally: the remote never commits, and nothing is pushed."""
    remote, local = repo_pair
    remote_head = git(remote, "rev-parse", "HEAD").strip()
    origin = git(local, "remote", "get-url", "origin").strip()
    origin_head = git(origin, "rev-parse", "HEAD").strip()
    service = make_service(remote)
    manager = JobManager(service, WritingAgent(remote), copilot_agent_config(enabled=True), "REDACTED")
    with TestClient(create_app(service, TOKEN, jobs=manager)) as api:
        job_id = run_job(api, remote, "job-a.txt")
        context = CommandContext(HttpClient("http://testserver", TOKEN, http_client=api), local.parent, default_registry())
        context.connection.metadata.project = remote.name
        branch_name = f"rca/{job_id[:8]}"

        context.registry.dispatch(f"/pull --job {job_id[:8]} --to-branch {branch_name} --yes", context)
        context.registry.dispatch('/commit -m "Review the job work" --yes', context)

    assert git(local, "rev-parse", "--abbrev-ref", "HEAD").strip() == branch_name
    assert git(local, "log", "-1", "--format=%s") == "Review the job work\n"
    assert git(local, "show", "--name-only", "--format=", "HEAD").split() == ["job-a.txt"]
    assert git(local, "status", "--porcelain") == ""
    assert git(local, "rev-parse", "main").strip() == remote_head  # the branch the pull left was not moved
    assert git(remote, "rev-parse", "HEAD").strip() == remote_head  # the server repository was not committed to
    assert git(origin, "rev-parse", "HEAD").strip() == origin_head  # nothing was pushed
    assert "Nothing was pushed." in capsys.readouterr().out
