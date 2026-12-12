from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from remote_code_assistant.client.http import HttpClient
from remote_code_assistant.config import AgentConfig
from remote_code_assistant.server.agents import CodingAgent
from remote_code_assistant.server.sync_app import create_sync_app
from remote_code_assistant.sync.snapshot_service import SnapshotService

TOKEN = "test-token-0123456789abcdef"


def copilot_agent_config(**overrides: object) -> AgentConfig:
    options: dict[str, object] = {
        "enabled": False,
        "allowed_tools": "write,shell(git:*),shell(python:*),shell(pytest:*),shell(npm:*)",
        **overrides,
    }
    return AgentConfig.model_validate({"name": "copilot", **options}).execution_settings()


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def write(repo: Path, rel: str, data: bytes | str) -> Path:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, str):
        data = data.encode("utf-8")
    path.write_bytes(data)
    return path


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "Test")
    git(path, "config", "core.autocrlf", "false")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit_all(repo: Path, message: str = "commit") -> None:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)


def tree_snapshot(root: Path) -> dict[str, bytes]:
    """All files in the working tree (excluding .git) with their bytes."""
    result: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d != ".git"]
        for name in filenames:
            full = Path(dirpath) / name
            result[full.relative_to(root).as_posix()] = full.read_bytes()
    return result


def can_symlink(tmp_path: Path) -> bool:
    try:
        os.symlink("target", tmp_path / "__probe_link")
    except (OSError, NotImplementedError):
        return False
    os.unlink(tmp_path / "__probe_link")
    return True


INITIAL_FILES = {
    "README.md": "# demo\n",
    "src/services/user_service.py": "def user():\n    return 1\n",
    "src/legacy/old_service.py": "OLD = True\n",
    "src/api/old_route.py": "ROUTE = '/old'\n",
    "docs/guide.txt": "guide\n",
}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A producer repository with one commit."""
    root = init_repo(tmp_path / "producer" / "my-app")
    for rel, content in INITIAL_FILES.items():
        write(root, rel, content)
    commit_all(root, "initial")
    return root


def make_repo_pair(tmp_path: Path, name: str = "my-app") -> tuple[Path, Path]:
    """A server clone and a local clone of ``name``, sharing the same initial commit."""
    origin = init_repo(tmp_path / "origin" / name)
    for rel, content in INITIAL_FILES.items():
        write(origin, rel, content)
    commit_all(origin, "initial")
    producer = tmp_path / "producer" / name
    consumer = tmp_path / "consumer" / name
    for target in (producer, consumer):
        target.parent.mkdir(parents=True, exist_ok=True)
        git(target.parent, "clone", "-q", "-c", "core.autocrlf=false", str(origin), target.name)
        git(target, "config", "core.autocrlf", "false")
        git(target, "config", "user.email", "test@example.com")
        git(target, "config", "user.name", "Test")
    return producer, consumer


@pytest.fixture
def repo_pair(tmp_path: Path) -> tuple[Path, Path]:
    """Producer and consumer clones sharing the same initial commit."""
    return make_repo_pair(tmp_path)


class FakeAgent(CodingAgent):
    def __init__(self, repo, *, delay=0, code=0):
        self.repo = repo
        self.delay = delay
        self.code = code
        self.process = None
        self.calls = 0
        self.prepared_options = None

    def prepare(self, prompt, model, *, allow_all=False, fusion_tier=None):
        self.prepared_options = (model, allow_all, fusion_tier)
        return "fake 1", [prompt]

    def start(self, job_id, arguments, token, stop):
        self.calls += 1
        code = (
            "import pathlib,sys,time; "
            f"pathlib.Path({str(self.repo / 'new.txt')!r}).write_text('agent output'); "
            f"print({token!r}, flush=True); time.sleep({self.delay}); sys.exit({self.code})"
        )
        self.process = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.PIPE)
        return self.process

    def cancel(self, job_id):
        if self.process and self.process.poll() is None:
            self.process.terminate()

    def finish(self, job_id):
        return []


def make_service(root: Path, **kwargs: int) -> SnapshotService:
    return SnapshotService(
        root,
        max_file_bytes=kwargs.get("max_file_bytes", 100 * 1024 * 1024),
        max_total_bytes=kwargs.get("max_total_bytes", 1024 * 1024 * 1024),
    )


@pytest.fixture
def client_factory() -> Iterator[Callable[..., HttpClient]]:
    """Build a HttpClient talking in-process to a producer app for ``root``."""
    clients: list[HttpClient] = []

    def factory(root: Path, token: str = TOKEN, **service_kwargs: int) -> HttpClient:
        app = create_sync_app(make_service(root, **service_kwargs), TOKEN)
        client = HttpClient("http://testserver", token, http_client=TestClient(app))
        clients.append(client)
        return client

    yield factory
    for client in clients:
        client.close()


@pytest.fixture(autouse=True)
def isolated_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Never pick up the developer's real configuration or environment."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("APPDATA", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.setenv("XDG_STATE_HOME", str(home))
    for key in list(os.environ):
        if key.startswith(("GIT_SYNC_", "RCA_")):
            monkeypatch.delenv(key)
    monkeypatch.chdir(tmp_path)
