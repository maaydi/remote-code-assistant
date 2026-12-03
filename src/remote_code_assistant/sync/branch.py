"""``/pull --to-branch``: create the review branch the pulled changes are applied on, and take it back on failure."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from remote_code_assistant.domain.exceptions import ConfigurationError, GitCommandError
from remote_code_assistant.git import cmd as gitcmd


@dataclass(frozen=True)
class BranchSwitch:
    name: str
    previous_branch: str | None  # None: HEAD was detached
    previous_head: str


def check_new_branch(root: Path, name: str) -> str:
    """Return the HEAD commit a branch called ``name`` would start from, or raise ``ConfigurationError``."""
    if name.startswith("-"):
        raise ConfigurationError(f"invalid branch name {name!r}")
    try:
        gitcmd.run_git(root, "check-ref-format", f"refs/heads/{name}")
    except GitCommandError as exc:
        raise ConfigurationError(f"invalid branch name {name!r}") from exc
    if gitcmd.run_git(root, "rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False).strip():
        raise ConfigurationError(f"branch {name!r} already exists; choose another name")
    head = gitcmd.head_commit(root)
    if head is None:
        raise ConfigurationError("--to-branch needs a repository with at least one commit")
    return head


def create_and_switch(root: Path, name: str) -> BranchSwitch:
    """Create ``name`` at HEAD and switch to it. Uncommitted local work comes along, as with ``git switch -c``."""
    head = check_new_branch(root, name)
    previous = gitcmd.current_branch(root)
    gitcmd.run_git(root, "checkout", "-q", "-b", name)
    return BranchSwitch(name, previous, head)


def undo_switch(root: Path, switch: BranchSwitch) -> None:
    """Go back to where the switch started and delete the branch it created (it has no commits of its own yet)."""
    if switch.previous_branch:
        gitcmd.run_git(root, "checkout", "-q", switch.previous_branch)
    else:
        gitcmd.run_git(root, "checkout", "-q", "--detach", switch.previous_head)
    gitcmd.run_git(root, "branch", "-q", "-D", switch.name)
