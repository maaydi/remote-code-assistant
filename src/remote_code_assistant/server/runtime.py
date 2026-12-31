"""Execution strategies for coding agents."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping
from pathlib import Path

from remote_code_assistant.config import AgentConfig
from remote_code_assistant.domain.enums import MODE_EXECUTABLE, MODE_REGULAR, MODE_SYMLINK
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.path_validator import safe_join, validate_symlink_target
from remote_code_assistant.sync.applier import FileApplier, backup_base
from remote_code_assistant.sync.conflicts import DeleteAction, WriteAction

PROVIDER_DOCKER_ENV: dict[str, dict[str, str]] = {
    "copilot": {"COPILOT_HOME": "/tmp/copilot"},
    "claude": {"CLAUDE_CONFIG_DIR": "/tmp/claude"},
}


def _agent_label(name: str) -> str:
    return "Copilot" if name == "copilot" else name.capitalize()


def _raise_walk_error(error: OSError) -> None:
    raise error


class ExecutionRuntime(ABC):
    @property
    def requires_token(self) -> bool:
        return True

    @abstractmethod
    def inspect(self) -> tuple[str, str]:
        """Return the installed agent's version and help."""

    @abstractmethod
    def start(
        self, job_id: str, arguments: list[str], token: str, stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        """Start a process in the selected runtime and return its output pipe."""

    @abstractmethod
    def cancel(self, job_id: str) -> None:
        """Stop the execution and all its descendants."""

    @abstractmethod
    def finish(self, job_id: str) -> list[str]:
        """Collect results and release execution resources."""


class HostRuntime(ExecutionRuntime):
    """Opt-in execution with the server account's credentials and permissions."""

    def __init__(
        self, root: Path, settings: AgentConfig, *, token_env: str = "COPILOT_GITHUB_TOKEN",
    ) -> None:
        self.root = root.resolve()
        self.settings = settings
        self.token_env = token_env
        self.executable: str | None = None
        self.processes: dict[str, subprocess.Popen[bytes]] = {}
        self.lock = threading.Lock()

    @property
    def requires_token(self) -> bool:
        return False

    @staticmethod
    def _environment() -> dict[str, str]:
        return {
            key: value for key, value in os.environ.items()
            if not key.upper().startswith(("RCA_", "GIT_SYNC_"))
        }

    def inspect(self) -> tuple[str, str]:
        label = _agent_label(self.settings.name)
        executable = shutil.which(os.path.expanduser(self.settings.executable))
        if executable is None:
            raise ConfigurationError(
                f"host {label} CLI was not found; install it or configure {self.settings.name}.executable"
            )
        executable = str(Path(executable).resolve())
        if os.name == "nt" and Path(executable).suffix.lower() in {".cmd", ".bat", ".ps1"}:
            raise ConfigurationError(
                f"host execution requires a native {self.settings.name}.exe, not a shell wrapper; "
                f"configure {self.settings.name}.executable to the official native executable"
            )
        outputs = []
        for option in ("--version", "--help"):
            try:
                result = subprocess.run(
                    [executable, option], cwd=self.root, env=self._environment(),
                    stdin=subprocess.DEVNULL, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=30, check=False,
                )
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                raise ConfigurationError(f"cannot inspect host {label} CLI: {exc}") from exc
            if result.returncode:
                raise ConfigurationError(
                    f"cannot inspect host {label} CLI (exit {result.returncode}): "
                    f"{result.stderr.strip() or result.stdout.strip()}"
                )
            outputs.append(result.stdout)
        self.executable = executable
        return outputs[0].strip(), outputs[1]

    def start(
        self, job_id: str, arguments: list[str], token: str, stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        if self.executable is None:
            raise ConfigurationError("host runtime has not been inspected")
        label = _agent_label(self.settings.name)
        env = self._environment()
        if token:
            env[self.token_env] = token
        with self.lock:
            if stop.is_set():
                raise InterruptedError("execution cancelled before host process startup")
            try:
                process = subprocess.Popen(
                    [self.executable, *arguments], cwd=self.root, env=env,
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    start_new_session=os.name != "nt",
                    creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
                )
            except (OSError, ValueError) as exc:
                raise ConfigurationError(f"cannot start host {label} CLI: {exc}") from exc
            self.processes[job_id] = process
            return process

    def cancel(self, job_id: str) -> None:
        with self.lock:
            process = self.processes.get(job_id)
        if process is None:
            return
        label = _agent_label(self.settings.name)
        if os.name != "nt":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                return
            except OSError as exc:
                raise ConfigurationError(f"cannot stop host {label} process group: {exc}") from exc
            return
        if process.poll() is not None:
            return
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=15, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ConfigurationError(f"cannot stop host {label} process tree: {exc}") from exc
        if result.returncode and process.poll() is None:
            raise ConfigurationError(
                f"cannot stop host {label} process tree: {result.stderr.strip() or result.stdout.strip()}"
            )

    def finish(self, job_id: str) -> list[str]:
        with self.lock:
            process = self.processes.get(job_id)
        if process is not None and process.poll() is None:
            self.cancel(job_id)
        with self.lock:
            self.processes.pop(job_id, None)
        return []


class DockerRuntime(ExecutionRuntime):
    def __init__(
        self, root: Path, settings: AgentConfig, *, forbidden_secrets: tuple[str, ...] = (),
        token_env: str = "COPILOT_GITHUB_TOKEN", extra_env: Mapping[str, str] | None = None,
    ) -> None:
        self.root = root.resolve()
        self.settings = settings
        self.token_env = token_env
        self.extra_env = dict(extra_env) if extra_env is not None else dict(PROVIDER_DOCKER_ENV.get(settings.name, {}))
        self.forbidden_secrets = tuple(secret.encode("utf-8") for secret in forbidden_secrets if secret)
        if not settings.image or settings.image.startswith("-") or any(c.isspace() for c in settings.image):
            raise ConfigurationError("invalid Docker image name")
        self.workspaces: dict[str, tuple[tempfile.TemporaryDirectory[str], Path, dict[str, tuple[str, str]]]] = {}
        self.docker_env: dict[str, str] | None = None
        self.user = "1000:1000" if os.name == "nt" else f"{os.getuid()}:{os.getgid()}"
        if os.name != "nt" and os.getuid() == 0:
            raise ConfigurationError(f"{_agent_label(settings.name)} execution requires a non-root server account")

    def _files(self, root: Path) -> dict[str, tuple[str, str]]:
        result: dict[str, tuple[str, str]] = {}
        total = 0
        for directory, dirs, files in os.walk(root, followlinks=False, onerror=_raise_walk_error):
            dirs[:] = [name for name in dirs if name != ".git"]
            for name in list(dirs):
                if (Path(directory) / name).is_symlink():
                    dirs.remove(name)
                    files.append(name)
            for name in files:
                if name == ".git":
                    continue
                path = Path(directory) / name
                rel = path.relative_to(root).as_posix()
                st = path.lstat()
                if stat.S_ISLNK(st.st_mode):
                    data = os.readlink(path).encode("utf-8")
                    mode = MODE_SYMLINK
                elif stat.S_ISREG(st.st_mode):
                    if st.st_nlink > 1:
                        raise ConfigurationError(f"refusing hard-linked project file: {rel}")
                    if st.st_size > self.settings.max_file_bytes:
                        raise ConfigurationError(f"workspace file exceeds configured limit: {rel}")
                    with path.open("rb") as stream:
                        data = stream.read(self.settings.max_file_bytes + 1)
                    if len(data) > self.settings.max_file_bytes:
                        raise ConfigurationError(f"workspace file exceeds configured limit: {rel}")
                    total += len(data)
                    if total > self.settings.max_workspace_bytes:
                        raise ConfigurationError("workspace exceeds configured size limit")
                    mode = MODE_EXECUTABLE if st.st_mode & stat.S_IXUSR else MODE_REGULAR
                else:
                    raise ConfigurationError(f"unsupported project file: {rel}")
                if any(secret in data for secret in self.forbidden_secrets):
                    raise ConfigurationError(f"project file contains a server credential: {rel}")
                result[rel] = (hashlib.sha256(data).hexdigest(), mode)
        return result

    def _base(self, *, network: bool) -> list[str]:
        env_flags: list[str] = []
        for key, value in self.extra_env.items():
            env_flags.extend(("--env", f"{key}={value}"))
        return [
            "docker", "run", "--rm", "--init", "--read-only", "--cap-drop=ALL",
            "--security-opt=no-new-privileges", "--pids-limit=256",
            "--memory=2g", "--cpus=2", "--user", self.user,
            "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=512m",
            "--env", "HOME=/tmp", *env_flags,
            *([] if network else ["--network=none"]),
        ]

    def inspect(self) -> tuple[str, str]:
        label = _agent_label(self.settings.name)
        env = os.environ.copy()
        try:
            if env.get("DOCKER_CONTEXT") or not env.get("DOCKER_HOST"):
                context = subprocess.run(
                    ["docker", "context", "inspect"], capture_output=True, text=True, timeout=15, check=True,
                )
                host = json.loads(context.stdout)[0]["Endpoints"]["docker"]["Host"]
            else:
                host = env["DOCKER_HOST"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, IndexError) as exc:
            raise ConfigurationError(f"cannot determine Docker context: {exc}") from exc
        if not (host.startswith("unix:///") or host.startswith("npipe:////./pipe/")):
            raise ConfigurationError(f"{label} requires a local Docker daemon (Unix socket or local named pipe)")
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = host
        self.docker_env = env
        outputs = []
        for option in ("--version", "--help"):
            command = [*self._base(network=False), "--entrypoint", self.settings.executable, self.settings.image, option]
            try:
                result = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False, env=env)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ConfigurationError(f"cannot inspect {label} in Docker: {exc}") from exc
            if result.returncode:
                raise ConfigurationError(
                    f"cannot inspect {label} in Docker (exit {result.returncode}): {result.stderr.strip()}"
                )
            outputs.append(result.stdout)
        return outputs[0].strip(), outputs[1]

    def start(
        self, job_id: str, arguments: list[str], token: str, stop: threading.Event,
    ) -> subprocess.Popen[bytes]:
        if self.docker_env is None:
            raise ConfigurationError("Docker runtime has not been inspected")
        label = _agent_label(self.settings.name)
        if not gitcmd.git_dir(self.root).resolve().is_relative_to(self.root):
            raise ConfigurationError(f"{label} execution requires Git metadata inside the project directory")
        temp = tempfile.TemporaryDirectory(prefix="rca-agent-")
        workspace = Path(temp.name) / "workspace"
        try:
            baseline = self._files(self.root)
            shutil.copytree(
                self.root, workspace, symlinks=True,
                ignore=lambda _path, names: {name for name in names if name == ".git"},
            )
            if self._files(workspace) != baseline or self._files(self.root) != baseline:
                raise ConfigurationError("project changed while preparing the isolated workspace")
            if "," in str(workspace):
                raise ConfigurationError("Docker cannot mount a workspace path containing a comma")
            if stop.is_set():
                raise InterruptedError("execution cancelled before container startup")
            self.workspaces[job_id] = (temp, workspace, baseline)
        except Exception:
            temp.cleanup()
            raise
        command = [
            *self._base(network=True), "--name", f"rca-{job_id}",
            "--mount", f"type=bind,src={workspace},dst=/workspace",
            "--workdir", "/workspace", "--env", self.token_env,
            "--entrypoint", self.settings.executable, self.settings.image, *arguments,
        ]
        env = self.docker_env.copy()
        env[self.token_env] = token
        try:
            return subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, env=env,
            )
        except (OSError, ValueError) as exc:
            self.workspaces.pop(job_id)
            temp.cleanup()
            raise ConfigurationError(f"cannot start Docker: {exc}") from exc

    def cancel(self, job_id: str) -> None:
        if not re.fullmatch(r"[a-f0-9]{32}", job_id):
            raise ValueError("invalid job ID")
        try:
            result = subprocess.run(
                ["docker", "kill", f"rca-{job_id}"], capture_output=True, text=True, timeout=15, check=False,
                env=self.docker_env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ConfigurationError(f"cannot stop Docker container: {exc}") from exc
        if result.returncode and "No such container" not in result.stderr:
            raise ConfigurationError(f"cannot stop Docker container: {result.stderr.strip()}")

    def finish(self, job_id: str) -> list[str]:
        temp, workspace, baseline = self.workspaces.pop(job_id)
        try:
            result = self._files(workspace)
            changed = sorted(path for path in baseline.keys() | result.keys() if baseline.get(path) != result.get(path))
            warnings = []
            if changed:
                try:
                    check = subprocess.run(
                        ["git", "--no-optional-locks", "check-ignore", "-z", "--stdin"],
                        cwd=self.root, input=b"".join(os.fsencode(path) + b"\0" for path in changed),
                        capture_output=True, check=False,
                    )
                except OSError as exc:
                    raise ConfigurationError(f"cannot check ignored files: {exc}") from exc
                if check.returncode not in (0, 1):
                    raise ConfigurationError(f"cannot check ignored files: {check.stderr.decode('utf-8', 'replace')}")
                ignored = {os.fsdecode(path) for path in check.stdout.split(b"\0") if path}
                if ignored:
                    warnings.append(f"Skipped {len(ignored)} Git-ignored file(s) in the isolated workspace.")
                changed = [path for path in changed if path not in ignored]
            current = self._files(self.root)
            conflicts = [path for path in changed if current.get(path) != baseline.get(path)]
            if conflicts:
                raise ConfigurationError("project changed during execution; no agent changes applied: " + ", ".join(conflicts))
            actions = []
            for path in changed:
                safe_join(self.root, path)
                if path not in result:
                    actions.append(DeleteAction(path))
                    continue
                target = workspace.joinpath(*path.split("/"))
                digest, mode = result[path]
                data = os.readlink(target).encode("utf-8") if mode == MODE_SYMLINK else target.read_bytes()
                if hashlib.sha256(data).hexdigest() != digest:
                    raise ConfigurationError(f"agent output changed while being applied: {path}")
                if mode == MODE_SYMLINK:
                    validate_symlink_target(self.root, path, data.decode("utf-8"))
                actions.append(WriteAction(path, data, mode, digest))
            if actions:
                applied = FileApplier(self.root, backup_base(self.root)).apply(actions, job_id)
                warnings.extend(applied.warnings)
            return warnings
        finally:
            temp.cleanup()


def create_runtime(
    root: Path, settings: AgentConfig, *, forbidden_secrets: tuple[str, ...] = (),
    token_env: str = "COPILOT_GITHUB_TOKEN", extra_env: Mapping[str, str] | None = None,
) -> ExecutionRuntime:
    if settings.runtime == "host":
        return HostRuntime(root, settings, token_env=token_env)
    return DockerRuntime(
        root, settings, forbidden_secrets=forbidden_secrets, token_env=token_env, extra_env=extra_env,
    )
