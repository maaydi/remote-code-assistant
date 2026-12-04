from enum import StrEnum


class FusionTier(StrEnum):
    STANDARD = "standard"
    HIGH = "high"
    MAX = "max"


class FileOperation(StrEnum):
    MODIFIED = "modified"
    ADDED = "added"
    DELETED = "deleted"
    RENAMED = "renamed"
    COPIED = "copied"

    @property
    def code(self) -> str:
        return {
            FileOperation.MODIFIED: "M",
            FileOperation.ADDED: "A",
            FileOperation.DELETED: "D",
            FileOperation.RENAMED: "R",
            FileOperation.COPIED: "C",
        }[self]

    @property
    def has_content(self) -> bool:
        return self is not FileOperation.DELETED

    @property
    def has_source(self) -> bool:
        return self in (FileOperation.RENAMED, FileOperation.COPIED)


class ContentEncoding(StrEnum):
    BASE64 = "base64"


class ConflictStrategy(StrEnum):
    """How a pull handles files whose local state differs from the server's base."""

    ABORT = "abort"
    SKIP = "skip"
    FORCE = "force"


# Git file modes (as reported by `git ls-tree`).
MODE_REGULAR = "100644"
MODE_EXECUTABLE = "100755"
MODE_SYMLINK = "120000"
MODE_GITLINK = "160000"
SUPPORTED_MODES = frozenset({MODE_REGULAR, MODE_EXECUTABLE, MODE_SYMLINK})
