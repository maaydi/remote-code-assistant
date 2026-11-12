"""Domain exceptions shared by producer, consumer and CLI."""

from __future__ import annotations


class GitSyncError(Exception):
    """Base class for all git-sync errors."""

    exit_code = 1


class GitCommandError(GitSyncError):
    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        self.git_args = args
        self.returncode = returncode
        self.stderr = stderr.strip()
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {self.stderr}")


class NotAGitRepositoryError(GitSyncError):
    pass


class ConfigurationError(GitSyncError):
    exit_code = 2


class ConcurrentModificationError(GitSyncError):
    """The producer working tree kept changing while a snapshot was being taken."""


class ChangeSetTooLargeError(GitSyncError):
    pass


class PathValidationError(GitSyncError):
    """An incoming path is unsafe (absolute, traversal, reserved, ...)."""


class SymlinkTraversalError(PathValidationError):
    """A path would traverse or create a symbolic link escaping the project root."""


class ChecksumMismatchError(GitSyncError):
    pass


class ConflictError(GitSyncError):
    exit_code = 3

    def __init__(self, conflicts: list) -> None:
        self.conflicts = conflicts
        super().__init__(f"{len(conflicts)} conflicting local file(s)")


class ApplyError(GitSyncError):
    """Applying the change set failed; the batch was rolled back."""


class RollbackError(GitSyncError):
    """Applying failed AND the rollback could not fully restore the previous state."""


class ProducerError(GitSyncError):
    exit_code = 4


class ProducerUnavailableError(ProducerError):
    pass


class AuthenticationError(ProducerError):
    pass


class RemoteConcurrentModificationError(ProducerError):
    pass
