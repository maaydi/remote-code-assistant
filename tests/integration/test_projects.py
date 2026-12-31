"""One server, several projects, chosen by name (the fixed in-process catalog; folders: test_folder_projects)."""

import json
import time

import pytest
from conftest import TOKEN, FakeAgent, commit_all, copilot_agent_config, git, make_repo_pair, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant.cli.main import app as cli
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.security import tokens
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.audit import AuditLog
from remote_code_assistant.server.jobs import JobManager, JobSlots
from remote_code_assistant.server.projects import (
    ProjectAccessError,
    ProjectRegistry,
    ProjectRequiredError,
    ProjectRuntime,
    UnknownProjectError,
)

AUTH = {"Authorization": f"Bearer {TOKEN}"}
EXECUTE = "/api/v1/agents/copilot/execute"


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture
def repos(tmp_path):
    """Two server repositories, ``alpha`` and ``beta`` (their local clones are not needed here)."""
    return {name: make_repo_pair(tmp_path, name)[0] for name in ("alpha", "beta")}


def build(repos, *, limit=1, delay=0, names=None):
    """A registry with a fake agent per project; ``names`` renames projects (public name -> repository)."""
    slots = JobSlots(limit)
    runtimes = []
    for name, root in (names or repos).items():
        service = make_service(root)
        settings = copilot_agent_config(enabled=True)
        jobs = JobManager(service, FakeAgent(root, delay=delay), settings, "REDACTED", name=name, slots=slots)
        runtimes.append(ProjectRuntime(name, service, jobs, settings))
    return ProjectRegistry(runtimes)


def job_request(project, key="k1"):
    return {"project": project, "prompt": "make changes", "idempotency_key": key}


def wait_done(api, project, job_id):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = api.get(f"/api/v1/jobs/{job_id}", params={"project": project}, headers=AUTH).json()
        if job["status"] in {"completed", "failed", "timeout", "cancelled"}:
            return job
        time.sleep(0.05)
    pytest.fail("job did not finish")


# ---------------------------------------------------------------- the registry itself
def test_registry_resolves_names_and_refuses_to_guess(repos):
    registry = build(repos)
    assert registry.names() == ["alpha", "beta"] and len(registry) == 2
    assert registry.resolve("beta").name == "beta"
    with pytest.raises(ProjectRequiredError, match="alpha, beta"):
        registry.resolve(None)
    with pytest.raises(UnknownProjectError, match="gamma"):
        registry.resolve("gamma")
    with pytest.raises(ProjectAccessError, match="'beta'"):
        registry.resolve("beta", allowed={"alpha"})
    assert registry.names({"beta"}) == ["beta"]
    only = build({"alpha": repos["alpha"]})
    assert only.resolve(None).name == "alpha"  # one project: naming it is optional


def test_registry_needs_a_project_and_rejects_duplicates(repos):
    with pytest.raises(ConfigurationError, match="at least one"):
        ProjectRegistry([])
    runtime = build({"alpha": repos["alpha"]}).resolve("alpha")
    with pytest.raises(ConfigurationError, match="listed twice"):
        ProjectRegistry([runtime, runtime])


# ---------------------------------------------------------------- selecting a project over HTTP
def test_projects_lists_names_only_and_every_project_route_needs_one(repos, tmp_path):
    with TestClient(create_app(build(repos), TOKEN)) as api:
        listed = api.get("/api/v1/projects", headers=AUTH)
        assert listed.json() == {"projects": ["alpha", "beta"]}
        assert str(tmp_path) not in listed.text  # names, never paths
        for path in ("/api/v1/status", "/api/v1/status/details", "/api/v1/jobs", "/api/v1/capabilities"):
            missing = api.get(path, headers=AUTH)
            assert missing.status_code == 400 and "alpha, beta" in missing.json()["detail"], path
            unknown = api.get(path, params={"project": "gamma"}, headers=AUTH)
            assert unknown.status_code == 404 and unknown.json()["detail"] == 'no project with name "gamma"', path
        assert api.post("/api/v1/changes", headers=AUTH, json={}).status_code == 400
        assert api.get("/health").status_code == 200  # never about a project


def test_each_project_has_its_own_working_tree_and_snapshots(repos):
    write(repos["alpha"], "only-in-alpha.txt", "a\n")
    with TestClient(create_app(build(repos), TOKEN)) as api:
        def files(project):
            body = api.get("/api/v1/status", params={"project": project}, headers=AUTH).json()
            return [item["path"] for item in body["files"]]

        assert files("alpha") == ["only-in-alpha.txt"] and files("beta") == []
        snapshot = api.post("/api/v1/changes", params={"project": "alpha"}, headers=AUTH, json={}).json()
        assert [item["path"] for item in snapshot["files"]] == ["only-in-alpha.txt"]
        change = f"/api/v1/changes/{snapshot['change_id']}"
        assert api.get(change, params={"project": "alpha"}, headers=AUTH).status_code == 200
        # a snapshot belongs to the project that made it
        assert api.get(change, params={"project": "beta"}, headers=AUTH).status_code == 404
        assert api.get(f"{change}/diff", params={"project": "beta"}, headers=AUTH).status_code == 404


def test_the_public_name_need_not_be_the_folder_name(repos):
    with TestClient(create_app(build(repos, names={"api": repos["alpha"]}), TOKEN)) as api:
        assert api.get("/api/v1/projects", headers=AUTH).json() == {"projects": ["api"]}
        assert api.get("/api/v1/status", params={"project": "api"}, headers=AUTH).status_code == 200
        assert api.get("/api/v1/status", params={"project": "alpha"}, headers=AUTH).status_code == 404
        caps = api.get("/api/v1/capabilities", params={"project": "api"}, headers=AUTH).json()
        assert caps["project"] == "api"
        job = api.post(EXECUTE, headers=AUTH, json=job_request("api")).json()
        assert job["project"] == "api"
        assert wait_done(api, "api", job["id"])["status"] == "completed"
        assert api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "k2")).status_code == 404


def test_one_project_stays_optional_and_unchanged(repos):
    with TestClient(create_app(build({"alpha": repos["alpha"]}), TOKEN)) as api:
        assert api.get("/api/v1/status", headers=AUTH).status_code == 200
        assert api.get("/api/v1/jobs", headers=AUTH).status_code == 200
        assert api.get("/api/v1/capabilities", headers=AUTH).json()["project"] == "alpha"


def test_commit_bundle_honors_read_scope_and_project_access(repos, tmp_path):
    tokens_path = tmp_path / "tokens.json"
    reader = tokens.create_token(tokens_path, "reader", "read", "alpha")
    runner = tokens.create_token(tokens_path, "runner", "run", "alpha")
    store = tokens.TokenStore(path=tokens_path)
    path = "/api/v1/commits/bundle"
    with TestClient(create_app(build(repos), None, tokens=store)) as api:
        assert api.get(path, params={"project": "alpha", "count": 1}).status_code == 401
        assert api.get(path, params={"project": "alpha", "count": 1}, headers=bearer(runner)).status_code == 403
        # a project the token may not use looks exactly like one that does not exist
        assert api.get(path, params={"project": "beta", "count": 1}, headers=bearer(reader)).status_code == 404
        exported = api.get(path, params={"project": "alpha", "count": 1}, headers=bearer(reader))
        assert exported.status_code == 200, exported.text
        assert exported.headers["Content-Type"] == "application/x-git-bundle"
        assert exported.headers["Cache-Control"] == "no-store"
        short = api.get(path, params={"project": "alpha", "count": 2}, headers=bearer(reader))
        assert short.status_code == 422 and "only 1" in short.json()["detail"]
        assert api.get(path, params={"project": "alpha", "count": 101}, headers=bearer(reader)).status_code == 422


def test_commit_bundle_refuses_merge_commits_and_oversized_exports(repo, monkeypatch):
    path = "/api/v1/commits/bundle"
    with TestClient(create_app(make_service(repo), TOKEN)) as api:
        monkeypatch.setattr("remote_code_assistant.git.history.MAX_BUNDLE_BYTES", 1)
        oversized = api.get(path, params={"count": 1}, headers=AUTH)
        assert oversized.status_code == 413 and "try fewer commits" in oversized.json()["detail"]

        git(repo, "checkout", "-b", "topic")
        write(repo, "topic.txt", "from topic\n")
        commit_all(repo, "Topic work")
        git(repo, "checkout", "main")
        git(repo, "merge", "--no-ff", "-m", "Merge topic", "topic")
        merge = api.get(path, params={"count": 1}, headers=AUTH)
        assert merge.status_code == 422 and "merge commit" in merge.json()["detail"]
        assert api.get("/api/v1/status", params={"project": "beta"}, headers=AUTH).status_code == 404


# ---------------------------------------------------------------- jobs: per project and across the server
def test_jobs_belong_to_their_project_and_can_run_side_by_side(repos):
    with TestClient(create_app(build(repos, limit=2, delay=1), TOKEN)) as api:
        first = api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "a"))
        second = api.post(EXECUTE, headers=AUTH, json=job_request("beta", "b"))
        assert first.status_code == 202 and second.status_code == 202  # two projects at once: allowed (limit 2)
        # each project still runs one job at a time
        again = api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "c"))
        assert again.status_code == 409 and "already running for this project" in again.json()["detail"]
        a, b = first.json()["id"], second.json()["id"]
        alpha_jobs = api.get("/api/v1/jobs", params={"project": "alpha"}, headers=AUTH).json()["jobs"]
        assert [job["id"] for job in alpha_jobs] == [a]
        # a job id means nothing in another project
        for route in (f"/api/v1/jobs/{a}", f"/api/v1/jobs/{a}/logs", f"/api/v1/jobs/{a}/changes",
                      f"/api/v1/jobs/{a}/stream"):
            assert api.get(route, params={"project": "beta"}, headers=AUTH).status_code == 404, route
        assert api.post(f"/api/v1/jobs/{a}/cancel", params={"project": "beta"}, headers=AUTH).status_code == 404
        assert api.get(f"/api/v1/jobs/{a}", headers=AUTH).status_code == 400
        assert wait_done(api, "alpha", a)["status"] == "completed"
        assert wait_done(api, "beta", b)["status"] == "completed"
    assert (repos["alpha"] / "new.txt").is_file() and (repos["beta"] / "new.txt").is_file()


def test_max_concurrent_jobs_limits_the_whole_server(repos):
    with TestClient(create_app(build(repos, limit=1, delay=1), TOKEN)) as api:
        first = api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "a"))
        assert first.status_code == 202
        refused = api.post(EXECUTE, headers=AUTH, json=job_request("beta", "b"))
        assert refused.status_code == 409 and "execution.max_concurrent_jobs" in refused.json()["detail"]
        assert api.get("/api/v1/jobs", params={"project": "beta"}, headers=AUTH).json() == {"jobs": []}
        assert wait_done(api, "alpha", first.json()["id"])["status"] == "completed"
        # the slot is free again, and the refused request left nothing behind
        accepted = api.post(EXECUTE, headers=AUTH, json=job_request("beta", "b"))
        assert accepted.status_code == 202
        assert wait_done(api, "beta", accepted.json()["id"])["status"] == "completed"


def test_cancelling_a_job_frees_its_slot(repos):
    with TestClient(create_app(build(repos, limit=1, delay=30), TOKEN)) as api:
        job = api.post(EXECUTE, headers=AUTH, json=job_request("alpha")).json()
        api.post(f"/api/v1/jobs/{job['id']}/cancel", params={"project": "alpha"}, headers=AUTH)
        assert wait_done(api, "alpha", job["id"])["status"] == "cancelled"
        assert api.post(EXECUTE, headers=AUTH, json=job_request("beta", "b")).status_code == 202


def test_slots_never_go_negative_and_reject_a_zero_limit():
    slots = JobSlots(1)
    assert slots.try_acquire() and not slots.try_acquire() and slots.active == 1
    slots.release()
    slots.release()
    assert slots.active == 0 and slots.try_acquire()
    with pytest.raises(ValueError):
        JobSlots(0)


def test_idempotent_replay_does_not_take_another_slot(repos):
    with TestClient(create_app(build(repos, limit=1, delay=1), TOKEN)) as api:
        first = api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "same")).json()
        replay = api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "same"))
        assert replay.status_code == 202 and replay.json()["id"] == first["id"]
        wait_done(api, "alpha", first["id"])


def test_leaving_the_server_stops_the_jobs_of_every_project(repos):
    registry = build(repos, limit=2, delay=30)
    with TestClient(create_app(registry, TOKEN)) as api:
        api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "a"))
        api.post(EXECUTE, headers=AUTH, json=job_request("beta", "b"))
    for runtime in registry:
        [job] = runtime.jobs.list()
        assert job.status in {"cancelled", "failed"}, (runtime.name, job.status)


def test_a_job_for_an_unknown_project_is_refused_before_anything_starts(repos):
    registry = build(repos)
    with TestClient(create_app(registry, TOKEN)) as api:
        refused = api.post(EXECUTE, headers=AUTH, json=job_request("gamma"))
        assert refused.status_code == 404 and refused.json()["detail"] == 'no project with name "gamma"'
        assert api.post("/api/v1/agents/other/execute", headers=AUTH, json=job_request("alpha")).status_code == 404
    assert all(runtime.jobs.list() == [] for runtime in registry)


# ---------------------------------------------------------------- checkpoints
def test_a_checkpoint_commits_in_the_named_project_only(repos):
    write(repos["alpha"], "feature.txt", "new\n")
    heads = {name: git(root, "rev-parse", "HEAD").strip() for name, root in repos.items()}
    with TestClient(create_app(build(repos), TOKEN)) as api:
        status = api.get("/api/v1/status", params={"project": "alpha"}, headers=AUTH).json()
        body = {"project": "alpha", "message": "add feature", "head": status["repository"]["head"],
                "files": status["files"]}
        # the same files presented for the other project do not match its working tree
        assert api.post("/api/v1/checkpoint", headers=AUTH, json={**body, "project": "beta"}).status_code == 409
        assert git(repos["beta"], "rev-parse", "HEAD").strip() == heads["beta"]
        done = api.post("/api/v1/checkpoint", headers=AUTH, json=body)
        assert done.status_code == 200 and done.json()["files"] == 1
        assert api.post("/api/v1/checkpoint", headers=AUTH, json={**body, "project": "gamma"}).status_code == 404
    assert git(repos["alpha"], "rev-parse", "HEAD").strip() != heads["alpha"]
    assert git(repos["beta"], "rev-parse", "HEAD").strip() == heads["beta"]


# ---------------------------------------------------------------- tokens limited to projects
def token_file(tmp_path, **projects):
    path = tmp_path / "tokens.json"
    return path, {name: tokens.create_token(path, name, "read,run,checkpoint", only) for name, only in projects.items()}


def test_a_token_limited_to_projects_sees_and_uses_only_those(repos, tmp_path):
    path, secrets = token_file(tmp_path, alice="alpha", everyone=None)
    store = tokens.TokenStore(TOKEN, path)
    with TestClient(create_app(build(repos), TOKEN, tokens=store)) as api:
        alice, everyone = bearer(secrets["alice"]), bearer(secrets["everyone"])
        assert api.get("/api/v1/projects", headers=alice).json() == {"projects": ["alpha"]}
        assert api.get("/api/v1/projects", headers=everyone).json() == {"projects": ["alpha", "beta"]}
        assert api.get("/api/v1/projects", headers=AUTH).json() == {"projects": ["alpha", "beta"]}
        assert api.get("/api/v1/status", params={"project": "alpha"}, headers=alice).status_code == 200
        # beta exists, but to alice it is answered exactly like a project that does not
        denied = api.get("/api/v1/status", params={"project": "beta"}, headers=alice)
        missing = api.get("/api/v1/status", params={"project": "nope"}, headers=alice)
        assert denied.status_code == missing.status_code == 404
        assert denied.json()["detail"] == 'no project with name "beta"'
        assert api.get("/api/v1/projects/beta", headers=alice).json() == denied.json()
        assert api.get("/api/v1/status", params={"project": "beta"}, headers=everyone).status_code == 200
        # every kind of route is guarded, including those that carry the project in the body
        assert api.post(EXECUTE, headers=alice, json=job_request("beta")).status_code == 404
        assert api.post(EXECUTE, headers=alice, json=job_request("alpha")).status_code == 202
        added = {"path": "x", "operation": "added", "mode": "100644", "size": 1, "sha256": "0" * 64, "oid": "1" * 40}
        commit = {"project": "beta", "message": "m", "files": [added]}
        assert api.post("/api/v1/checkpoint", headers=alice, json=commit).status_code == 404
        assert api.get("/api/v1/jobs", params={"project": "beta"}, headers=alice).status_code == 404
        caps = api.get("/api/v1/capabilities", params={"project": "alpha"}, headers=alice).json()
        assert caps["token_projects"] == ["alpha"]
        assert api.get("/api/v1/capabilities", params={"project": "alpha"}, headers=AUTH).json()["token_projects"] == []
        # an unknown name is still "unknown", and nothing was started for beta
        assert api.get("/api/v1/status", params={"project": "gamma"}, headers=alice).status_code == 404
        wait_done(api, "alpha", api.get("/api/v1/jobs", params={"project": "alpha"}, headers=AUTH).json()["jobs"][0]["id"])


def test_project_limits_are_stored_listed_and_survive_a_rotation(tmp_path):
    path = tmp_path / "t.json"
    secret = tokens.create_token(path, "ci", "read", "alpha, beta")
    tokens.create_token(path, "open", "read")
    raw = json.loads(path.read_text())["tokens"]
    assert raw[0]["projects"] == ["alpha", "beta"] and "projects" not in raw[1]  # unlimited tokens look as before
    rotated = tokens.rotate_token(path, "ci")
    assert rotated != secret
    [ci] = [r for r in tokens.read_records(path) if r.name == "ci"]
    assert ci.projects == ("alpha", "beta")
    store = tokens.TokenStore(None, path)
    assert store.authenticate(rotated).projects == frozenset({"alpha", "beta"})
    assert store.projects_of("ci") == ["alpha", "beta"] and store.projects_of("open") == []


@pytest.mark.parametrize("bad", ["../x", "a b", "con", "x" * 65])
def test_a_token_cannot_be_limited_to_an_invalid_project_name(tmp_path, bad):
    with pytest.raises(ConfigurationError, match="not allowed"):
        tokens.create_token(tmp_path / "t.json", "x", "read", bad)


def test_token_cli_accepts_and_lists_project_limits(tmp_path):
    from typer.testing import CliRunner
    runner = CliRunner()
    file = str(tmp_path / "t.json")
    created = runner.invoke(cli, ["token", "create", "ci", "--scopes", "read", "--projects", "alpha", "--file", file])
    assert created.exit_code == 0, created.output
    assert "only project(s) alpha" in created.output
    listed = runner.invoke(cli, ["token", "list", "--file", file])
    assert "projects: alpha" in listed.output
    rotated = runner.invoke(cli, ["token", "rotate", "ci", "--file", file])
    assert rotated.exit_code == 0 and "only project(s) alpha" in rotated.output
    bad = runner.invoke(cli, ["token", "create", "x", "--projects", "../etc", "--file", file])
    assert bad.exit_code == 2


# ---------------------------------------------------------------- audit
def test_the_audit_log_names_the_project_but_never_the_query(repos, tmp_path):
    path = tmp_path / "audit.jsonl"
    with TestClient(create_app(build(repos), TOKEN, audit=AuditLog(path))) as api:
        api.get("/api/v1/projects", headers=AUTH)
        api.get("/api/v1/status", params={"project": "beta", "include_untracked": "false"}, headers=AUTH)
        api.post(EXECUTE, headers=AUTH, json=job_request("alpha", "k"))
        api.get("/api/v1/status", params={"project": "no-such-project"}, headers=AUTH)
        wait_done(api, "alpha", api.get("/api/v1/jobs", params={"project": "alpha"}, headers=AUTH).json()["jobs"][0]["id"])
    text = path.read_text()
    entries = [json.loads(line) for line in text.splitlines()]
    assert [(e["path"], e["project"], e["status"]) for e in entries[:4]] == [
        ("/api/v1/projects", "-", 200),
        ("/api/v1/status", "beta", 200),
        (EXECUTE, "alpha", 202),
        ("/api/v1/status", "-", 404),  # a name the server does not know is not echoed into the log
    ]
    for forbidden in ("include_untracked", "no-such-project", "make changes"):
        assert forbidden not in text
