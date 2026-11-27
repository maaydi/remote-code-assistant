"""/run: start an agent job on the server and stream its output."""

from __future__ import annotations

import re
from uuid import uuid4

from pydantic import ValidationError

from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.jobs import follow_job
from remote_code_assistant.client.commands.parser import flag, option, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerUnavailableError
from remote_code_assistant.models import AgentRequest

DEFAULT_AGENT = "copilot"  # until the server reports its default (capabilities, Phase 4)
_AGENT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")


class Run(Command):
    def command(self) -> str:
        return "/run"

    def group(self) -> str:
        return "Run"

    def documentation(self) -> str:
        return (
            '/run "task" | --prompt "task" [--agent name] [--timeout seconds] [--model name] [--dry-run] '
            "[--idempotency-key key] - Start an agent job on the server and stream its output. "
            'Example: /run "Implement task T001"'
        )

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/run", arguments, [
            option("--prompt"), option("--agent"), option("--timeout"), option("--model"),
            option("--idempotency-key"), flag("--dry-run"),
        ], positionals=1)
        if parsed.positionals and "--prompt" in parsed.values:
            raise ConfigurationError('give the task either as /run "task" or with --prompt, not both')
        prompt = parsed.get("--prompt") or (parsed.positionals[0] if parsed.positionals else None)
        if prompt is None:
            raise ConfigurationError('/run requires a task: /run "task text"')
        agent = parsed.get("--agent", DEFAULT_AGENT) or DEFAULT_AGENT
        if not _AGENT_NAME.fullmatch(agent):
            raise ConfigurationError(f"invalid agent name {agent!r}")
        try:
            timeout = int(parsed.values["--timeout"]) if "--timeout" in parsed.values else None
            request = AgentRequest(
                project=context.require_project(), prompt=prompt, model=parsed.get("--model"),
                timeout=timeout, dry_run=parsed.has("--dry-run"),
                idempotency_key=parsed.get("--idempotency-key") or uuid4().hex,
            )
        except (ValueError, ValidationError) as exc:
            raise ConfigurationError(f"invalid /run arguments: {exc}") from exc
        try:
            job = context.connection.start_job(agent, request)
        except ServerUnavailableError:
            output.echo("Connection interrupted; retrying the same request...", err=True)
            job = context.connection.start_job(agent, request)  # same idempotency key: no second job
        limit = f"  timeout={timeout}s" if timeout else ""
        output.say(output.REMOTE, f"job {job.id}  agent={agent}{limit}")
        follow_job(context, job.id)
