from remote_code_assistant.cli.pull import pull_and_apply
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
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
            "/pull [--dry-run] [--force | --skip-conflicts] [--yes | -y] [--no-untracked]"
            " - Preview, confirm and apply the remote changes to your LOCAL working tree. Example: /pull --dry-run"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/pull", arguments, [
            flag("--dry-run"), flag("--force"), flag("--skip-conflicts"),
            flag("--yes", "-y"), flag("--no-untracked"),
        ])
        if parsed.has("--force") and parsed.has("--skip-conflicts"):
            raise ConfigurationError("--force and --skip-conflicts are mutually exclusive")
        context.require_project()
        strategy = (
            ConflictStrategy.FORCE if parsed.has("--force")
            else ConflictStrategy.SKIP if parsed.has("--skip-conflicts")
            else ConflictStrategy.ABORT
        )
        pull_and_apply(
            PullService(context.local_project, context.connection),
            strategy=strategy, dry_run=parsed.has("--dry-run"), yes=parsed.has("--yes"),
            include_untracked=not parsed.has("--no-untracked"),
        )
