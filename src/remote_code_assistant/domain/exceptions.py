"""Domain exceptions shared by the server, the client and the CLI."""

from __future__ import annotations


class RcaError(Exception):
    """Base class for all Remote Code Assistant errors."""

    exit_code = 1


class GitCommandError(RcaError):
    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        self.git_args = args
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {self.stderr}")


class NotAGitRepositoryError(RcaError):
    pass


class ConfigurationError(RcaError):
    exit_code = 2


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
    exit_code = 3

    def __init__(self, conflicts: list) -> None:
        self.conflicts = conflicts
        super().__init__(f"{len(conflicts)} conflicting local file(s)")


class ApplyError(RcaError):
    """Applying the change set failed; the batch was rolled back."""


class RollbackError(RcaError):
    """Applying failed AND the rollback could not fully restore the previous state."""


class ServerError(RcaError):
    exit_code = 4


class ServerUnavailableError(ServerError):
    pass


class AuthenticationError(ServerError):
    pass


class RemoteConcurrentModificationError(ServerError):
    pass
