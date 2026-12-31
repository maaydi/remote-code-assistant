import typer

from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git.history import MAX_IMPORT_COMMITS
from remote_code_assistant.sync.import_commits import import_target, replay_bundle


class ImportCommits(Command):
    def command(self) -> str:
        return "/import-commits"

    def group(self) -> str:
        return "Sync"

    def documentation(self) -> str:
        return (
            f"/import-commits N [--yes | -y] - Cherry-pick the last N server commits (1-{MAX_IMPORT_COMMITS})"
            " onto your current local branch. Requires a clean working tree and index."
            " Example: /import-commits 3"
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse(self.command(), arguments, [flag("--yes", "-y")], positionals=1)
        try:
            count = int(parsed.positionals[0]) if parsed.positionals else 0
        except ValueError:
            count = 0
        if not 1 <= count <= MAX_IMPORT_COMMITS:
            raise ConfigurationError(f"/import-commits requires a count from 1 to {MAX_IMPORT_COMMITS}")
        project = context.require_project()
        root = context.require_local_clone()
        target = import_target(root)
        question = f"Cherry-pick the last {count} commit(s) from {project!r} onto LOCAL branch {target.branch!r}?"
        if not parsed.has("--yes") and not output.confirm(question):
            output.echo("Aborted. No commits were imported.")
            raise typer.Exit(1)
        data = context.connection.commit_bundle(count)
        replay_bundle(root, target, f"{context.connection.base_url}\0{project}", data, count)
        output.ok(output.LOCAL, f"imported {count} commit(s) onto {target.branch}. Nothing was pushed.")
