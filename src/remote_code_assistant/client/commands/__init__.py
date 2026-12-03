"""Built-in slash commands. Register additional strategies in :func:`default_registry`."""

from remote_code_assistant.client.commands.checkpoint import Checkpoint
from remote_code_assistant.client.commands.commit import Commit
from remote_code_assistant.client.commands.diff import Diff
from remote_code_assistant.client.commands.doctor import Doctor
from remote_code_assistant.client.commands.exit import Exit
from remote_code_assistant.client.commands.help import Help
from remote_code_assistant.client.commands.info import Info
from remote_code_assistant.client.commands.jobs import Cancel, Jobs, Logs
from remote_code_assistant.client.commands.projects import Projects
from remote_code_assistant.client.commands.prompts import Prompts
from remote_code_assistant.client.commands.pull import Pull
from remote_code_assistant.client.commands.registry import Alias, CommandRegistry
from remote_code_assistant.client.commands.run import Run
from remote_code_assistant.client.commands.status import Status
from remote_code_assistant.client.commands.undo import Undo
from remote_code_assistant.client.commands.use import Use

# Removed in 4.0. Each prints one deprecation line and runs its replacement.
DEPRECATED_ALIASES = (
    Alias("/fetch", "/pull", "/pull"),
    Alias("/copilot", "/run", "/run --agent copilot", before=("--agent", "copilot")),
    Alias("/job", "/logs", "/logs <id> --follow", after=("--follow",)),
    Alias("/cd", "/use", "/use"),
)


def default_registry() -> CommandRegistry:
    return CommandRegistry(
        [
            Help(), Info(), Doctor(), Use(), Exit(),
            Projects(), Status(), Jobs(), Logs(),
            Run(), Prompts(), Cancel(),
            Pull(), Diff(), Undo(), Commit(),
            Checkpoint(),
        ],
        [*DEPRECATED_ALIASES, Alias("/quit", "/exit", "/exit", deprecated=False)],
    )
