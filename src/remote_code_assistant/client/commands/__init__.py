"""Built-in Git commands. Register additional strategies here."""

from remote_code_assistant.client.commands.change_directory import ChangeDirectory
from remote_code_assistant.client.commands.copilot import Cancel, Copilot, Job, Jobs
from remote_code_assistant.client.commands.exit import Exit
from remote_code_assistant.client.commands.git_commit import GitCommit
from remote_code_assistant.client.commands.git_fetch import GitFetch
from remote_code_assistant.client.commands.git_status import GitStatus
from remote_code_assistant.client.commands.help import Help
from remote_code_assistant.client.commands.projects import Projects
from remote_code_assistant.client.commands.registry import CommandRegistry


def default_registry() -> CommandRegistry:
    return CommandRegistry(
        [
            Help(),
            Projects(),
            ChangeDirectory(),
            GitStatus(),
            GitFetch(),
            GitCommit(),
            Copilot(),
            Jobs(),
            Job(),
            Cancel(),
            Exit(),
        ]
    )
