from remote_code_assistant.cli.pull import fetch_and_apply
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.enums import ConflictStrategy
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.sync.service import PullService


class GitFetch(Command):
    def command(self) -> str:
        return "/fetch"

    def documentation(self) -> str:
        return (
            "/fetch [--dry-run] [--force | --skip-conflicts] [--yes | -y] [--no-untracked]"
            " - Preview and safely apply remote changes. Example: /fetch --dry-run"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        allowed = {"--dry-run", "--force", "--skip-conflicts", "--yes", "-y", "--no-untracked"}
        unknown = set(arguments) - allowed
        if unknown:
            raise ConfigurationError(f"unknown /fetch option(s): {', '.join(sorted(unknown))}")
        if "--force" in arguments and "--skip-conflicts" in arguments:
            raise ConfigurationError("--force and --skip-conflicts are mutually exclusive")
        context.require_project()
        strategy = (
            ConflictStrategy.FORCE if "--force" in arguments
            else ConflictStrategy.SKIP if "--skip-conflicts" in arguments
            else ConflictStrategy.ABORT
        )
        service = PullService(context.local_project, context.connection)
        fetch_and_apply(
            service, strategy=strategy, dry_run="--dry-run" in arguments,
            yes="--yes" in arguments or "-y" in arguments,
            include_untracked="--no-untracked" not in arguments,
            source="server",
        )
