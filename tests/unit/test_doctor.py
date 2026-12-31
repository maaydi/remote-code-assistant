"""Every /doctor check against a scripted fake server: ok, warn, fail and skip."""

import json
import subprocess

import httpx
import pytest

from remote_code_assistant import __version__
from remote_code_assistant.client.doctor import DoctorReport, run_checks
from remote_code_assistant.client.http import HttpClient

ORDER = ["server", "token", "project", "tls", "version", "projects_root", "local_repo", "git", "agent", "remote_tree"]
MAJOR, MINOR = (int(part) for part in __version__.split(".")[:2])
HEALTH = {"status": "ok", "service": "remote-code-assistant-server", "version": __version__, "api_version": "v1"}
AGENT = {
    "name": "copilot", "enabled": True, "available": True, "version": "copilot 1.0.114",
    "runtime": "docker", "missing_flags": [], "reason": None,
}
LIMITS = {"timeout": 1800, "max_timeout": 3600, "max_output_bytes": 2097152, "max_jobs": 1000}
ADDED = {"path": "a.txt", "operation": "added", "mode": "100644", "size": 1, "sha256": "0" * 64, "oid": "1" * 40}


def capabilities(**agent):
    return {
        "version": __version__, "api_version": "v1", "project": "my-app", "default_agent": "copilot",
        "agents": [{**AGENT, **agent}], "limits": LIMITS, "tls": False, "started_at": "2026-11-27T10:00:00Z",
    }


def status(files=()):
    return {
        "repository": {"name": "my-app", "branch": "main", "head": None},
        "created_at": "2026-11-27T10:00:00Z", "files": list(files), "skipped": [], "total_size": 0,
    }


def healthy_routes():
    return {
        "/health": HEALTH,
        "/api/v1/projects": {"projects": ["my-app"]},
        "/api/v1/capabilities": capabilities(),
        "/api/v1/status": status(),
    }


class Server:
    """A fake server: each path maps to a JSON body, a ``(status, body)`` pair or an exception to raise."""

    def __init__(self, overrides=None):
        self.routes = {**healthy_routes(), **(overrides or {})}
        self.requests = []

    def handle(self, request):
        self.requests.append((request.url.path, dict(request.url.params)))
        entry = self.routes.get(request.url.path)
        if entry is None:
            return httpx.Response(404, json={"detail": "Not Found"})
        if isinstance(entry, Exception):
            raise entry
        code, body = entry if isinstance(entry, tuple) else (200, entry)
        return httpx.Response(code, json=body)

    def client(self):
        transport = httpx.MockTransport(self.handle)
        return HttpClient(
            "http://testserver", "dummy-token",
            http_client=httpx.Client(transport=transport, base_url="http://testserver"),
        )


def diagnose(server, local, **options):
    """Run the checks from inside ``local``, whose parent is the projects root (the fake server has my-app)."""
    options.setdefault("server_url", "http://127.0.0.1:8765")
    options.setdefault("verify_tls", True)
    with server.client() as client:
        return run_checks(client=client, projects_root=local.parent, here=local, **options)


def by_id(report: DoctorReport):
    return {check.id: check for check in report.checks}


# ------------------------------------------------------------------- the whole run
def test_a_healthy_setup_passes_every_check_in_order(repo):
    server = Server()
    report = diagnose(server, repo)
    assert [check.id for check in report.checks] == ORDER
    assert {check.status for check in report.checks} == {"ok"}
    assert report.ok
    checks = by_id(report)
    assert "answers" in checks["server"].detail and __version__ in checks["server"].detail
    assert "my-app" in checks["token"].detail
    assert "branch main" in checks["local_repo"].detail
    assert checks["git"].detail.startswith("git version")
    assert "copilot 1.0.114" in checks["agent"].detail and "(docker)" in checks["agent"].detail
    assert checks["remote_tree"].detail == "clean (branch main)"
    assert report.server_version == __version__
    assert report.server_started_at is not None and report.server_started_at.tzinfo is not None


def test_doctor_asks_the_server_to_recheck_its_agents(repo):
    server = Server()
    diagnose(server, repo)
    assert ("/api/v1/capabilities", {"refresh": "true", "project": "my-app"}) in server.requests


def test_the_report_is_json_with_a_stable_shape(repo):
    document = json.loads(json.dumps(diagnose(Server(), repo).to_dict()))
    assert set(document) == {"ok", "client_version", "server", "checks"}
    assert document["ok"] is True and document["client_version"] == __version__
    assert document["server"] == {
        "url": "http://127.0.0.1:8765", "version": __version__, "started_at": "2026-11-27T10:00:00+00:00",
    }
    for check in document["checks"]:
        assert set(check) == {"id", "title", "status", "detail", "hint"}
        assert check["status"] in {"ok", "warn", "fail", "skip"}
    assert [check["id"] for check in document["checks"]] == ORDER


def test_warnings_do_not_fail_the_report_but_a_failure_does(repo):
    warned = diagnose(Server(), repo, server_url="http://rca.example.test:8765")
    assert by_id(warned)["tls"].status == "warn" and warned.ok
    failed = diagnose(Server({"/api/v1/projects": (401, {"detail": "no"})}), repo)
    assert not failed.ok and not failed.to_dict()["ok"]


# --------------------------------------------------------------------- 1 server
def test_an_unreachable_server_fails_and_skips_what_depends_on_it(repo):
    report = diagnose(Server({"/health": httpx.ConnectError("refused")}), repo)
    checks = by_id(report)
    assert checks["server"].status == "fail"
    assert "cannot reach server" in checks["server"].detail
    assert "rca server" in checks["server"].hint and "firewall" in checks["server"].hint
    for skipped in ("token", "version", "agent", "remote_tree"):
        assert checks[skipped].status == "skip" and checks[skipped].detail.startswith("skipped:")
    # Checks that do not need the server still run; the clone check needs to know the project first.
    assert [checks[name].status for name in ("tls", "projects_root", "git")] == ["ok", "ok", "ok"]
    assert checks["local_repo"].status == "skip"
    assert report.server_version is None and report.server_started_at is None


def test_a_missing_server_url_is_reported_not_raised(repo):
    report = run_checks(client=None, server_url=None, verify_tls=True, projects_root=repo.parent, here=repo)
    checks = by_id(report)
    assert checks["server"].status == "fail" and "no server URL" in checks["server"].detail
    assert "rca init --server-url" in checks["server"].hint
    assert checks["tls"].status == "skip" and checks["token"].status == "skip"
    assert checks["git"].status == "ok" and checks["projects_root"].status == "ok"
    assert checks["local_repo"].status == "skip"  # which clone depends on the server's projects
    assert report.to_dict()["server"] is None


def test_something_that_is_not_a_server_of_this_version_fails(repo):
    not_found = by_id(diagnose(Server({"/health": (404, {"detail": "Not Found"})}), repo))["server"]
    assert not_found.status == "fail" and "HTTP 404" in not_found.detail
    garbage = by_id(diagnose(Server({"/health": {"hello": "world"}}), repo))["server"]
    assert garbage.status == "fail" and "invalid response" in garbage.detail


# ---------------------------------------------------------------------- 2 token
def test_a_rejected_token_fails_with_the_fix_and_skips_authenticated_checks(repo):
    report = diagnose(Server({"/api/v1/projects": (401, {"detail": "bad token"})}), repo)
    checks = by_id(report)
    assert checks["token"].status == "fail" and "rejected the token" in checks["token"].detail
    assert "RCA_TOKEN" in checks["token"].hint and "both machines" in checks["token"].hint
    assert checks["server"].status == "ok" and checks["version"].status == "ok"  # /health needs no token
    assert checks["agent"].status == "skip" and checks["remote_tree"].status == "skip"


def test_a_server_error_while_checking_the_token_is_a_failure(repo):
    token = by_id(diagnose(Server({"/api/v1/projects": (500, {"detail": "boom"})}), repo))["token"]
    assert token.status == "fail" and "HTTP 500" in token.detail


# ------------------------------------------------------------------------ 3 tls
@pytest.mark.parametrize("url, verify, expected, mentions", [
    ("http://127.0.0.1:8765", True, "ok", "loopback"),
    ("http://localhost:8765", True, "ok", "loopback"),
    ("https://rca.example.test", True, "ok", "certificate verification"),
    ("http://rca.example.test:8765", True, "warn", "plain HTTP to a non-loopback host"),
    ("https://rca.example.test", False, "warn", "verification is disabled"),
])
def test_transport_security(repo, url, verify, expected, mentions):
    check = by_id(diagnose(Server(), repo, server_url=url, verify_tls=verify))["tls"]
    assert check.status == expected and mentions in check.detail
    assert (check.hint is not None) is (expected == "warn")


def test_plain_http_and_disabled_verification_are_both_reported(repo):
    check = by_id(diagnose(Server(), repo, server_url="http://rca.example.test", verify_tls=False))["tls"]
    assert check.status == "warn"
    assert "plain HTTP" in check.detail and "verification is disabled" in check.detail
    assert "--tls-cert" in check.hint and "SSH tunnel" in check.hint


# ---------------------------------------------------------------------- 4 version
@pytest.mark.parametrize("client_version, expected, hint", [
    (__version__, "ok", None),
    (f"{MAJOR}.{MINOR}.99", "ok", None),
    (f"{MAJOR}.{MINOR + 1}.0", "warn", "Upgrade the server"),
    (f"{MAJOR + 1}.0.0", "fail", "Upgrade the server"),
    ("not-a-version", "warn", None),
])
def test_version_compatibility(repo, client_version, expected, hint):
    check = by_id(diagnose(Server(), repo, client_version=client_version))["version"]
    assert check.status == expected
    assert hint is None or hint in check.hint
    if expected != "ok" and hint:
        assert check.detail == f"client {client_version}, server {__version__}"
        assert "pip install -U ." in check.hint
        assert "remote-code-assistant" not in check.hint  # not published on an index: no `pip install NAME`


def test_an_older_client_is_told_to_upgrade_itself(repo):
    server = Server({"/health": {**HEALTH, "version": f"{MAJOR}.{MINOR + 1}.0"}})
    check = by_id(diagnose(server, repo))["version"]
    assert check.status == "warn" and "Upgrade the client" in check.hint


def test_a_different_api_version_is_a_failure(repo):
    check = by_id(diagnose(Server({"/health": {**HEALTH, "api_version": "v2"}}), repo))["version"]
    assert check.status == "fail" and "API v2 vs v1" in check.detail
    assert "pip install -U ." in check.hint and "remote-code-assistant" not in check.hint


# ------------------------------------------------------------------------ 5, 6 git
def test_a_missing_git_executable_fails_and_skips_the_repository_check(repo, monkeypatch):
    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr("remote_code_assistant.client.doctor.subprocess.run", no_git)
    checks = by_id(diagnose(Server(), repo))
    assert checks["git"].status == "fail" and "PATH" in checks["git"].hint
    assert checks["local_repo"].status == "skip" and "git is not available" in checks["local_repo"].detail


def test_git_failing_to_report_its_version_is_a_failure(repo, monkeypatch):
    monkeypatch.setattr(
        "remote_code_assistant.client.doctor.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, stdout="", stderr="broken install"),
    )
    git = by_id(diagnose(Server(), repo))["git"]
    assert git.status == "fail" and "broken install" in git.detail


def test_a_project_folder_that_is_not_a_git_clone_fails_with_the_fix(tmp_path):
    plain = tmp_path / "root" / "my-app"
    plain.mkdir(parents=True)
    check = by_id(diagnose(Server(), plain))["local_repo"]
    assert check.status == "fail" and "is not a Git working tree" in check.detail
    assert "git init" in check.hint


def test_a_project_without_a_local_clone_is_only_a_warning(tmp_path):
    (tmp_path / "root").mkdir()
    check = by_id(diagnose(Server(), tmp_path / "root" / "my-app"))["local_repo"]
    assert check.status == "warn" and "no local clone yet" in check.detail and "/run" in check.hint


# ----------------------------------------------------------------------- 7 agent
@pytest.mark.parametrize("agent, expected, detail, hint", [
    ({"enabled": False, "available": False, "version": None, "reason": "disabled in the server configuration"},
     "warn", "disabled on the server", "/pull work without it"),
    ({"available": False, "version": None, "reason": "cannot determine Docker context: nope"},
     "fail", "is not ready: cannot determine Docker context", "docker build -t rca-copilot:latest docker/copilot"),
    ({"available": False, "version": None, "runtime": "host", "reason": "host Copilot CLI was not found"},
     "fail", "(host) is not ready", "copilot login"),
    ({"available": False, "missing_flags": ["--stream", "--no-ask-user"], "reason": "lacks options"},
     "fail", "missing options: --stream, --no-ask-user", "COPILOT_VERSION"),
    ({"available": False, "version": "copilot 1", "reason": "COPILOT_GITHUB_TOKEN is not set on the server"},
     "fail", "COPILOT_GITHUB_TOKEN", "environment and restart"),
    ({"name": "claude", "available": False, "version": None, "reason": "cannot determine Docker context: nope"},
     "fail", "claude (docker) is not ready", "docker build -t rca-claude:latest docker/claude"),
    ({"name": "claude", "available": False, "version": None, "runtime": "host", "reason": "host Claude CLI was not found"},
     "fail", "claude (host) is not ready", "claude auth login"),
    ({"name": "claude", "available": False, "missing_flags": ["--print"], "reason": "lacks options"},
     "fail", "missing options: --print", "CLAUDE_CODE_VERSION"),
    ({"name": "claude", "available": False, "version": "2.1.334", "reason": "ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN is not set on the server"},
     "fail", "ANTHROPIC_API_KEY", "ANTHROPIC_API_KEY"),
    ({"name": "claude", "version": "2.1.334"}, "ok", "claude 2.1.334 (docker) is ready", None),
    ({}, "ok", "copilot 1.0.114 (docker) is ready", None),
])
def test_agent_states_have_a_diagnosis_and_a_fix_per_runtime(repo, agent, expected, detail, hint):
    caps = capabilities(**agent)
    if "name" in agent:
        caps["default_agent"] = agent["name"]
    check = by_id(diagnose(Server({"/api/v1/capabilities": caps}), repo))["agent"]
    assert check.status == expected and detail in check.detail
    assert (hint is None and check.hint is None) or hint in check.hint


def test_doctor_only_fails_for_enabled_agents(repo):
    copilot_ready = {**AGENT}
    claude_disabled = {
        "name": "claude", "enabled": False, "available": False,
        "version": None, "runtime": "docker", "missing_flags": [], "reason": "disabled",
    }
    caps_disabled = {**capabilities(), "agents": [copilot_ready, claude_disabled]}
    only_default = by_id(diagnose(Server({"/api/v1/capabilities": caps_disabled}), repo))["agent"]
    assert only_default.status == "ok" and "copilot 1.0.114 (docker) is ready" in only_default.detail

    claude_broken = {
        "name": "claude", "enabled": True, "available": False,
        "version": None, "runtime": "docker", "missing_flags": [],
        "reason": "ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN is not set on the server",
    }
    caps_broken = {**capabilities(), "agents": [copilot_ready, claude_broken]}
    both_enabled_one_broken = by_id(diagnose(Server({"/api/v1/capabilities": caps_broken}), repo))["agent"]
    assert both_enabled_one_broken.status == "fail"
    assert "claude (docker) is not ready" in both_enabled_one_broken.detail
    assert "ANTHROPIC_API_KEY" in both_enabled_one_broken.hint

    claude_ready = {
        "name": "claude", "enabled": True, "available": True,
        "version": "2.1.334", "runtime": "docker", "missing_flags": [], "reason": None,
    }
    caps_ready = {**capabilities(), "agents": [copilot_ready, claude_ready]}
    both_ready = by_id(diagnose(Server({"/api/v1/capabilities": caps_ready}), repo))["agent"]
    assert both_ready.status == "ok"
    assert "copilot 1.0.114 (docker)" in both_ready.detail and "claude 2.1.334 (docker)" in both_ready.detail


def test_a_server_without_the_capabilities_route_is_a_warning(repo):
    server = Server({"/api/v1/capabilities": (404, {"detail": "Not Found"})})
    report = diagnose(server, repo)
    check = by_id(report)["agent"]
    assert check.status == "warn" and "does not report its agents" in check.detail
    assert "Upgrade the server" in check.hint
    assert report.ok and report.server_started_at is None


# ------------------------------------------------------------- 8 remote working tree
def test_the_remote_working_tree_is_reported_without_judging_it(repo):
    pending = by_id(diagnose(Server({"/api/v1/status": status([ADDED])}), repo))["remote_tree"]
    assert pending.status == "ok" and "1 pending change(s) on branch main" in pending.detail


def test_a_failing_status_call_is_reported(repo):
    check = by_id(diagnose(Server({"/api/v1/status": (500, {"detail": "git inspection failed"})}), repo))["remote_tree"]
    assert check.status == "fail" and "HTTP 500" in check.detail


# ------------------------------------------------------------------ old backups
def test_backups_from_a_2x_pull_are_mentioned_only_when_present(repo):
    assert "old_backups" not in by_id(diagnose(Server(), repo))
    folder = repo / ".git" / "git-sync" / "backups"
    folder.mkdir(parents=True)
    assert "old_backups" not in by_id(diagnose(Server(), repo))  # an empty folder is nothing to mention
    (folder / "20260101-job").mkdir()
    (folder / "20260102-job").mkdir()
    report = diagnose(Server(), repo)
    assert report.checks[-1].id == "old_backups"
    check = by_id(report)["old_backups"]
    assert check.status == "ok" and "2 backup(s) from a 2.x pull" in check.detail
    assert ".git/rca/backups" in check.detail and "delete" in check.hint
    assert report.ok
