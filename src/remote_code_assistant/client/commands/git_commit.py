import typer
from pydantic import ValidationError

from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import CommitRequest
from remote_code_assistant.sync.service import PullService


class GitCommit(Command):
    def command(self) -> str:
        return "/commit"

    def documentation(self) -> str:
        return (
            '/commit -m "message" [--author "Name <email>"] [--yes | -y]'
            " - Commit already fetched remote changes in the server repository (no push)."
            ' Example: /commit -m "Add login page"'
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        values: dict[str, str] = {}
        yes = False
        index = 0
        while index < len(arguments):
            option = arguments[index]
            if option in {"--yes", "-y"} and not yes:
                yes = True
                index += 1
                continue
            name = "--message" if option == "-m" else option
            if name not in {"--message", "--author"} or name in values:
                raise ConfigurationError(f"unknown or duplicate /commit option: {option}")
            if index + 1 >= len(arguments):
                raise ConfigurationError(f"{option} requires a value")
            values[name] = arguments[index + 1]
            index += 2
        if not values.get("--message", "").strip():
            raise ConfigurationError('/commit requires a message: /commit -m "message"')
        project = context.require_project()

        change_set = context.connection.create_change_set()
        for skipped in change_set.skipped:
            typer.secho(f"Not committed (not transferable): {skipped.path} ({skipped.reason})",
                        fg=typer.colors.YELLOW, err=True)
        if not change_set.files:
            typer.echo("No remote changes to commit.")
            return
        plan = PullService(context.local_project, context.connection).prepare(change_set)
        missing = [ev.change for ev in plan.evaluations if not ev.up_to_date]
        if missing:
            for change in missing:
                typer.echo(f"  {change.operation.code} {change.display}", err=True)
            raise ConfigurationError(
                f"{len(missing)} remote change(s) are not in the local project yet; run /fetch before /commit"
            )

        try:
            request = CommitRequest(
                project=project, message=values["--message"], author=values.get("--author"),
                head=change_set.repository.head, files=change_set.to_summary().files,
            )
        except ValidationError as exc:
            raise ConfigurationError(f"invalid /commit arguments: {exc}") from exc
        branch = change_set.repository.branch or "(detached HEAD)"
        typer.echo(f"Remote changes to commit on {branch}:")
        for change in request.files:
            typer.echo(f"  {change.operation.code} {change.display}")
        if not yes and not typer.confirm(f"\nCommit {len(request.files)} file(s) on the server?", default=False):
            typer.echo("Aborted. Nothing was committed.")
            raise typer.Exit(1)
        result = context.connection.commit(request)
        typer.secho(
            f"Committed {result.commit[:12]} on {result.branch or '(detached HEAD)'} "
            f"({result.files} file(s)). Nothing was pushed.",
            fg=typer.colors.GREEN,
        )
