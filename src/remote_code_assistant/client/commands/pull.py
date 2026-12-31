from pathlib import Path

from remote_code_assistant.cli.pull import pull_and_apply
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.jobs import resolve_job_id
from remote_code_assistant.client.commands.parser import flag, option, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.enums import ConflictStrategy
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.sync.service import PullService


class Pull(Command):
    """Copy REMOTE working-tree changes into the LOCAL working tree (never touches local index/HEAD)."""

    def command(self) -> str:
        return "/pull"

    def group(self) -> str:
        return "Sync"

    def documentation(self) -> str:
        return (
            "/pull [--job id] [--to-branch name] [--as-patch file] [--dry-run] [--force | --skip-conflicts] "
            "[--yes | -y] [--no-untracked] - Preview, confirm and apply the remote changes to your LOCAL working "
            "tree. --job: only what that job changed; --to-branch: on a new local branch; --as-patch: write a "
            "patch and touch nothing (e.g. /pull --job 4f2a91c0 --to-branch rca/4f2a91c0). Example: /pull --dry-run"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/pull", arguments, [
            flag("--dry-run"), flag("--force"), flag("--skip-conflicts"),
            flag("--yes", "-y"), flag("--no-untracked"),
            option("--job"), option("--to-branch"), option("--as-patch"),
        ])
        if parsed.has("--force") and parsed.has("--skip-conflicts"):
            raise ConfigurationError("--force and --skip-conflicts are mutually exclusive")
        if "--as-patch" in parsed.values:
            for other in ("--to-branch", "--dry-run", "--yes"):
                if parsed.has(other) or other in parsed.values:
                    raise ConfigurationError(
                        f"--as-patch writes one file and changes nothing else; it cannot be combined with {other}"
                    )
        if "--job" in parsed.values and parsed.has("--no-untracked"):
            raise ConfigurationError("--no-untracked cannot be combined with --job (a job's changes are fixed)")
        context.require_project()
        strategy = (
            ConflictStrategy.FORCE if parsed.has("--force")
            else ConflictStrategy.SKIP if parsed.has("--skip-conflicts")
            else ConflictStrategy.ABORT
        )
        job = parsed.get("--job")
        patch = parsed.get("--as-patch")
        pull_and_apply(
            PullService(context.require_local_clone(), context.connection),
            strategy=strategy, dry_run=parsed.has("--dry-run"), yes=parsed.has("--yes"),
            include_untracked=not parsed.has("--no-untracked"),
            job_id=resolve_job_id(context, job, "/pull --job") if job is not None else None,
            to_branch=parsed.get("--to-branch"),
            as_patch=Path(patch) if patch is not None else None,
        )
