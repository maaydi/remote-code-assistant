"""Where pulls are recorded: the transactions under ``<git-dir>/rca/backups`` that ``/undo`` and ``/commit`` read."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from remote_code_assistant.sync.applier import COMMITTED_FILE, META_FILE, UNDONE_FILE, backup_base

KIND_PULL = "pull"


@dataclass(frozen=True)
class PullRecord:
    directory: Path
    created_at: str
    label: str

    @property
    def committed(self) -> bool:
        return (self.directory / COMMITTED_FILE).exists()


def latest_pull(root: Path) -> PullRecord | None:
    """The most recent pull that has not been undone; None when there is none.

    Pulls made before 3.1 wrote no ``meta.json`` and are ignored: they recorded too little to be used.
    """
    backups = backup_base(root) / "backups"
    if not backups.is_dir():
        return None
    for directory in sorted((p for p in backups.iterdir() if p.is_dir()), reverse=True):
        if (directory / UNDONE_FILE).exists() or not (directory / META_FILE).is_file():
            continue
        try:
            meta = json.loads((directory / META_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if meta.get("kind") == KIND_PULL:
            return PullRecord(directory, str(meta.get("created_at", "")), str(meta.get("label", "")))
    return None


def mark_committed(record: PullRecord, commit: str) -> None:
    (record.directory / COMMITTED_FILE).write_text(commit, encoding="utf-8")
