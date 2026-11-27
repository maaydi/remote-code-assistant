import typer
from pydantic import ValidationError

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import warn
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.parser import flag, option, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.models import CommitRequest
from remote_code_assistant.sync.service import PullService

RESERVED_COMMIT_MESSAGE = (
    "'/commit' is ambiguous and is not available.\n"
    '  To commit on the REMOTE server repository:  /checkpoint -m "message"\n'
    "  To commit LOCALLY:                          git commit   (in your local clone)"
)


class Checkpoint(Command):
    """A Git commit made in the REMOTE server repository. Never pushes."""

    def command(self) -> str:
        return "/checkpoint"

    def group(self) -> str:
        return "Remote Git"

    def documentation(self) -> str:
        return (
            '/checkpoint -m "message" [--author "Name <email>"] [--yes | -y]'
            " - Commit changes you already pulled, in the REMOTE server repository (no push)."
            ' Example: /checkpoint -m "Add login page"'
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/checkpoint", arguments, [
            option("--message", "-m"), option("--author"), flag("--yes", "-y"),
        ])
        message = parsed.get("--message") or ""
        if not message.strip():
            raise ConfigurationError('/checkpoint requires a message: /checkpoint -m "message"')
        project = context.require_project()

        snapshot = context.connection.create_change_set()
        for skipped in snapshot.skipped:
            warn(f"not checkpointed (not transferable): {skipped.path} ({skipped.reason})")
        if not snapshot.files:
            output.say(output.REMOTE, "no remote changes to commit.")
            return
        plan = PullService(context.local_project, context.connection).prepare(snapshot)
        missing = [ev.change for ev in plan.evaluations if not ev.up_to_date]
        if missing:
            for change in missing:
                output.echo(f"  {change.operation.code} {change.display}", err=True)
            raise ConfigurationError(
                f"{len(missing)} remote change(s) are not in the local project yet; run /pull before /checkpoint"
            )

        try:
            request = CommitRequest(
                project=project, message=message, author=parsed.get("--author"),
                head=snapshot.repository.head, files=snapshot.to_summary().files,
            )
        except ValidationError as exc:
            raise ConfigurationError(f"invalid /checkpoint arguments: {exc}") from exc
        branch = snapshot.repository.branch or "(detached HEAD)"
        output.say(output.REMOTE, f"changes to commit on {branch}:")
        for item in request.files:
            output.echo(f"  {item.operation.code} {item.display}")
        question = f"\nCommit {len(request.files)} file(s) in the REMOTE server repository?"
        if not parsed.has("--yes") and not output.confirm(question):
            output.echo("Aborted. Nothing was committed.")
            raise typer.Exit(1)
        result = context.connection.commit(request)
        output.ok(
            output.REMOTE,
            f"committed {result.commit[:7]} on {result.branch or '(detached HEAD)'}"
            f" ({result.files} file(s)). Nothing was pushed.",
        )


class Commit(Command):
    """Reserved: ``/commit`` meant "commit on the server", which is not what Git users expect."""

    def command(self) -> str:
        return "/commit"

    def group(self) -> str:
        return "Remote Git"

    def hidden(self) -> bool:
        return True

    def documentation(self) -> str:
        return "/commit - Reserved and not available: use /checkpoint (remote) or git commit (local)."

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        raise ConfigurationError(RESERVED_COMMIT_MESSAGE)  # exit 2, no network call
