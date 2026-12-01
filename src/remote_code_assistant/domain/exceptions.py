"""Domain exceptions shared by the server, the client and the CLI."""

from __future__ import annotations

# Process exit codes, identical for ``rca <command>`` and the same slash command in a script.
EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_SERVER = 3
EXIT_CONFLICTS = 4
EXIT_JOB_FAILED = 5
EXIT_JOB_TIMEOUT = 6
EXIT_JOB_CANCELLED = 7
EXIT_INTERRUPTED = 130


class RcaError(Exception):
    """Base class for all Remote Code Assistant errors."""

    exit_code = EXIT_FAILED


class GitCommandError(RcaError):
    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        self.git_args = args
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {self.stderr}")


class NotAGitRepositoryError(RcaError):
    pass


class ConfigurationError(RcaError):
    exit_code = EXIT_USAGE


class ConcurrentModificationError(RcaError):
    """The server working tree kept changing while a snapshot was being taken."""


class ChangeSetTooLargeError(RcaError):
    pass


class PathValidationError(RcaError):
    """An incoming path is unsafe (absolute, traversal, reserved, ...)."""


class SymlinkTraversalError(PathValidationError):
    """A path would traverse or create a symbolic link escaping the project root."""


class ChecksumMismatchError(RcaError):
    pass


class ConflictError(RcaError):
    exit_code = EXIT_CONFLICTS

    def __init__(self, conflicts: list) -> None:
        self.conflicts = conflicts
        super().__init__(f"{len(conflicts)} conflicting local file(s)")


class ApplyError(RcaError):
    """Applying the pulled changes failed; the batch was rolled back."""


class RollbackError(RcaError):
    """Applying failed AND the rollback could not fully restore the previous state."""


class ServerError(RcaError):
    """The server answered with an error (exit 1); unreachable or unauthorized servers exit 3."""


class ServerUnavailableError(ServerError):
    exit_code = EXIT_SERVER


class AuthenticationError(ServerError):
    exit_code = EXIT_SERVER


class ServerNotFoundError(ServerError):
    """The requested server endpoint or resource does not exist."""


class RemoteConcurrentModificationError(ServerError):
    pass
