"""5.0: a server serves every Git repository in its projects root, found while it runs."""

import os
import shutil
import stat
import sys
import threading
import time

import pytest
from conftest import TOKEN, FakeAgent, commit_all, copilot_agent_config, init_repo, make_service, write
from fastapi.testclient import TestClient

from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.security import tokens
from remote_code_assistant.server import projects as projects_module
from remote_code_assistant.server.api import create_app
from remote_code_assistant.server.jobs import JobManager, JobSlots
from remote_code_assistant.server.projects import (
    FolderProjects,
    InvalidProjectNameError,
    ProjectAccessError,
    ProjectRequiredError,
    ProjectRuntime,
    UnknownProjectError,
)

AUTH = {"Authorization": f"Bearer {TOKEN}"}
EXECUTE = "/api/v1/agents/copilot/execute"


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "projects"
    for name in ("alpha", "beta"):
        repo = init_repo(base / name)
        write(repo, "README.md", f"# {name}\n")
        commit_all(repo, "initial")
    return base


def factory(*, delay=0, built=None, slots=None):
    """Builds a runtime with a fake agent; records each build in ``built``."""
    shared = slots or JobSlots(4)

    def build(spec):
        if built is not None:
            built.append(spec.name)
        service = make_service(spec.root)
        settings = copilot_agent_config(enabled=True)
        jobs = JobManager(service, FakeAgent(spec.root, delay=delay), settings, "REDACTED", name=spec.name, slots=shared)
        return ProjectRuntime(spec.name, service, jobs, settings)

    return build


def catalog(root, **kwargs):
    options = {key: kwargs.pop(key) for key in ("ttl", "min_rescan", "clock", "exclude") if key in kwargs}
    return FolderProjects(root, factory(**kwargs), **options)


def rmtree(path):
    """Remove a repository; Git makes some object files read-only, which Windows refuses to delete."""
    def writable(func, target, _):
        os.chmod(target, stat.S_IWRITE)
        func(target)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=writable)
    else:
        shutil.rmtree(path, onerror=writable)


def wait_done(api, project, job_id):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        job = api.get(f"/api/v1/jobs/{job_id}", params={"project": project}, headers=AUTH).json()
        if job["status"] in {"completed", "failed", "timeout", "cancelled"}:
            return job
        time.sleep(0.05)
    pytest.fail("job did not finish")


# ---------------------------------------------------------------- the catalog
def test_projects_are_the_repositories_in_the_root(root):
    projects = catalog(root)
    assert projects.names() == ["alpha", "beta"]
    assert projects.names({"beta"}) == ["beta"]
    assert projects.resolve("beta").root == (root / "beta").resolve()


def test_a_request_must_name_its_project_even_when_there_is_only_one(tmp_path):
    only = tmp_path / "one"
    init_repo(only / "alpha")
    with pytest.raises(ProjectRequiredError, match="no project selected"):
        catalog(only).resolve(None)  # a second clone must never change what an unnamed request means


def test_unknown_names_say_so_and_invalid_names_never_reach_the_disk(root, monkeypatch):
    projects = catalog(root)
    with pytest.raises(UnknownProjectError, match='^no project with name "undefined"$'):
        projects.resolve("undefined")
    scans = []
    monkeypatch.setattr(projects_module, "discover", lambda *args: scans.append(args) or [])
    for bad in ("..", "../alpha", "a/b", "a\\b", "con", "x" * 65, "alpha.", ".git", ""):
        with pytest.raises(InvalidProjectNameError):
            projects.resolve(bad)
    with pytest.raises(ProjectAccessError):
        projects.resolve("alpha", allowed={"beta"})
    assert scans == []


def test_the_projects_root_must_exist(tmp_path):
    with pytest.raises(ConfigurationError, match="not a directory"):
        catalog(tmp_path / "missing")


def test_a_new_clone_is_served_without_a_restart(root):
    clock = Clock()
    projects = catalog(root, clock=clock, ttl=5, min_rescan=1)
    assert projects.names() == ["alpha", "beta"]
    init_repo(root / "gamma")
    assert projects.names() == ["alpha", "beta"]  # the scan is reused for a few seconds ...
    assert projects.names(refresh=True) == ["alpha", "beta", "gamma"]  # ... unless asked to look again
    init_repo(root / "delta")
    clock.now += 1.5
    assert projects.resolve("delta").name == "delta"  # asking for it by name looks again at once


def test_unknown_names_do_not_rescan_more_than_once_a_second(root, monkeypatch):
    clock = Clock()
    projects = catalog(root, clock=clock, ttl=5, min_rescan=1)
    projects.names()
    scans = []
    real = projects_module.discover
    monkeypatch.setattr(projects_module, "discover", lambda *args: scans.append(1) or real(*args))
    for _ in range(20):
        with pytest.raises(UnknownProjectError):
            projects.resolve("guess")
    assert scans == []
    clock.now += 1.1
    with pytest.raises(UnknownProjectError):
        projects.resolve("guess")
    assert len(scans) == 1


def test_excluded_folders_are_not_served(root):
    assert catalog(root, exclude=["b*"]).names() == ["alpha"]
    with pytest.raises(UnknownProjectError):
        catalog(root, exclude=["b*"]).resolve("beta")


def test_a_project_is_built_once_on_first_use_even_under_concurrent_requests(root):
    built = []
    projects = catalog(root, built=built)
    assert built == []  # discovering builds nothing
    results, barrier = [], threading.Barrier(20)

    def ask():
        barrier.wait()
        results.append(projects.resolve("alpha"))

    threads = [threading.Thread(target=ask) for _ in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert built == ["alpha"] and len({id(runtime) for runtime in results}) == 1
    assert [runtime.name for runtime in projects.runtimes()] == ["alpha"]


def test_a_removed_folder_is_gone_at_once_and_its_runtime_dropped(root):
    projects = catalog(root)
    projects.resolve("beta")
    rmtree(root / "beta")
    assert projects.names(refresh=True) == ["alpha"]
    with pytest.raises(UnknownProjectError):
        projects.resolve("beta")
    assert projects.runtimes() == []


def test_a_running_job_outlives_its_folder_and_finishes(root, monkeypatch):
    projects = catalog(root, delay=1)
    with TestClient(create_app(projects, TOKEN)) as api:
        job = api.post(EXECUTE, headers=AUTH, json={"project": "beta", "prompt": "x", "idempotency_key": "k"}).json()
        runtime = projects.resolve("beta")
        # The folder disappears while the job runs (simulated: Windows cannot delete a folder in use).
        real = projects_module.discover
        monkeypatch.setattr(
            projects_module, "discover", lambda *args: [s for s in real(*args) if s.name != "beta"],
        )
        projects.names(refresh=True)
        assert projects.runtimes() == [runtime]  # kept: its job is still running
        assert api.get("/api/v1/status", params={"project": "beta"}, headers=AUTH).status_code == 404
        deadline = time.monotonic() + 20
        while runtime.busy and time.monotonic() < deadline:
            time.sleep(0.05)
        assert runtime.jobs.get(job["id"]).status == "completed"
        projects.names(refresh=True)
        assert projects.runtimes() == []


def test_a_folder_that_only_looks_like_a_repository_is_unknown(root):
    (root / "fake").mkdir()
    (root / "fake" / ".git").write_text("gitdir: /nowhere\n")
    projects = catalog(root)
    assert "fake" in projects.names()  # cheap scan: it has a .git
    with pytest.raises(UnknownProjectError):
        projects.resolve("fake")  # the first real use checks it, and nothing is built for it
    assert projects.runtimes() == []


# ---------------------------------------------------------------- over HTTP
def test_projects_are_listed_by_name_only_and_found_by_name(root, tmp_path):
    with TestClient(create_app(catalog(root), TOKEN)) as api:
        listed = api.get("/api/v1/projects", headers=AUTH)
        assert listed.json() == {"projects": ["alpha", "beta"]} and str(tmp_path) not in listed.text
        init_repo(root / "gamma")
        assert api.get("/api/v1/projects", params={"refresh": "true"}, headers=AUTH).json() == {
            "projects": ["alpha", "beta", "gamma"]
        }
        found = api.get("/api/v1/projects/beta", headers=AUTH)
        assert found.status_code == 200, found.text
        assert found.json() == {"name": "beta", "agents": ["copilot"], "execution_enabled": True}
        missing = api.get("/api/v1/projects/undefined", headers=AUTH)
        assert missing.status_code == 404 and missing.json() == {"detail": 'no project with name "undefined"'}
        assert api.get("/api/v1/projects/beta").status_code == 401


@pytest.mark.parametrize("bad", ["con", "x" * 65, "alpha.", "a%20b", "%2e%2e"])
def test_invalid_names_are_rejected_over_http(root, bad):
    with TestClient(create_app(catalog(root), TOKEN)) as api:
        assert api.get(f"/api/v1/projects/{bad}", headers=AUTH).status_code in {400, 404}
        response = api.get("/api/v1/status", params={"project": bad.replace("%20", " ")}, headers=AUTH)
        assert response.status_code == 400 and response.json()["detail"] == "invalid project name"


def test_every_project_route_needs_a_project(root):
    with TestClient(create_app(catalog(root), TOKEN)) as api:
        for path in ("/api/v1/status", "/api/v1/jobs", "/api/v1/capabilities"):
            missing = api.get(path, headers=AUTH)
            assert missing.status_code == 400 and "no project selected" in missing.json()["detail"], path
        assert api.post(EXECUTE, headers=AUTH, json={"prompt": "x", "idempotency_key": "k"}).status_code == 422


def test_each_project_has_its_own_tree_jobs_and_capabilities(root):
    write(root / "alpha", "only-alpha.txt", "a\n")
    with TestClient(create_app(catalog(root), TOKEN)) as api:
        alpha = api.get("/api/v1/status", params={"project": "alpha"}, headers=AUTH).json()
        beta = api.get("/api/v1/status", params={"project": "beta"}, headers=AUTH).json()
        assert [f["path"] for f in alpha["files"]] == ["only-alpha.txt"] and beta["files"] == []
        caps = api.get("/api/v1/capabilities", params={"project": "beta"}, headers=AUTH).json()
        assert caps["project"] == "beta"
        job = api.post(EXECUTE, headers=AUTH, json={"project": "beta", "prompt": "x", "idempotency_key": "k"})
        assert job.status_code == 202, job.text
        assert wait_done(api, "beta", job.json()["id"])["status"] == "completed"
        assert api.get("/api/v1/jobs", params={"project": "alpha"}, headers=AUTH).json() == {"jobs": []}
    assert (root / "beta" / "new.txt").is_file() and not (root / "alpha" / "new.txt").exists()


def test_a_limited_token_sees_its_projects_and_nothing_else(root, tmp_path):
    path = tmp_path / "tokens.json"
    alice = tokens.create_token(path, "alice", "read", "alpha")
    store = tokens.TokenStore(TOKEN, path)
    with TestClient(create_app(catalog(root), TOKEN, tokens=store)) as api:
        headers = {"Authorization": f"Bearer {alice}"}
        assert api.get("/api/v1/projects", headers=headers).json() == {"projects": ["alpha"]}
        hidden = api.get("/api/v1/projects/beta", headers=headers)
        absent = api.get("/api/v1/projects/zeta", headers=headers)
        assert hidden.status_code == absent.status_code == 404
        assert hidden.json() == {"detail": 'no project with name "beta"'}
