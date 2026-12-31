"""/run: start an agent job on the server and stream its output."""

from __future__ import annotations

import re
from uuid import uuid4

from pydantic import ValidationError

from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.base import Command
from remote_code_assistant.client.commands.info import load_capabilities
from remote_code_assistant.client.commands.jobs import follow_job
from remote_code_assistant.client.commands.parser import flag, option, parse
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.config.prompts import placeholders, render
from remote_code_assistant.domain.enums import FusionTier
from remote_code_assistant.domain.exceptions import ConfigurationError, ServerUnavailableError
from remote_code_assistant.models import AgentRequest

FALLBACK_AGENT = "copilot"  # for servers too old to report their default agent
_AGENT_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_TEMPLATE = re.compile(r"@[A-Za-z][A-Za-z0-9_-]*")  # a task that merely starts with @ and has spaces is plain text


class Run(Command):
    def command(self) -> str:
        return "/run"

    def group(self) -> str:
        return "Run"

    def documentation(self) -> str:
        return (
            '/run "task" | @template [key=value ...] | --prompt "task" [--agent name] [--timeout seconds] '
            "[--model name] [--allow-all] [--fusion-tier standard|high|max] [--dry-run] "
            "[--idempotency-key key] [--poll] - Start an agent job on the server and "
            "stream its output (--poll: plain polling instead of a live stream). --allow-all bypasses tool "
            "permission prompts for the job. @template runs a [prompts] entry "
            "of your configuration (see /prompts). Example: /run @implement task=T001 --agent claude"
        )

    def completes(self) -> str | None:
        return "template"

    @staticmethod
    def _server_default(context: CommandContext) -> str:
        capabilities = load_capabilities(context)
        return capabilities.default_agent if capabilities else FALLBACK_AGENT

    @staticmethod
    def _expand(context: CommandContext, invocation: str, arguments: list[str]) -> str:
        name = invocation[1:]
        template = context.prompts.get(name)
        if template is None:
            known = ", ".join(f"@{n}" for n in sorted(context.prompts)) or "none defined"
            raise ConfigurationError(
                f"unknown prompt template @{name} ({known}); define it under [prompts] in your configuration"
            )
        values: dict[str, str] = {}
        for argument in arguments:
            key, separator, value = argument.partition("=")
            if not separator or not key.isidentifier():
                raise ConfigurationError(f"template arguments look like key=value, not {argument!r}")
            if key in values:
                raise ConfigurationError(f"duplicate template argument {key}")
            values[key] = value
        needed = placeholders(template)
        unknown = [key for key in values if key not in needed]
        if unknown:
            raise ConfigurationError(
                f"@{name} has no placeholder {{{unknown[0]}}}; it uses: {', '.join(needed) or 'none'}"
            )
        missing = [key for key in needed if key not in values]
        if missing:
            example = " ".join(f"{key}=..." for key in missing)
            raise ConfigurationError(f"@{name} needs {', '.join(missing)}: /run @{name} {example}")
        return render(template, values)

    def execute(self, context: CommandContext, arguments: list[str]) -> None:
        parsed = parse("/run", arguments, [
            option("--prompt"), option("--agent"), option("--timeout"), option("--model"),
            option("--fusion-tier"), flag("--allow-all"),
            option("--idempotency-key"), flag("--dry-run"), flag("--poll"),
        ], positionals=None)
        first = parsed.positionals[0] if parsed.positionals else None
        templated = first is not None and _TEMPLATE.fullmatch(first) is not None
        if not templated and len(parsed.positionals) > 1:
            raise ConfigurationError(
                f"/run takes at most 1 argument; unexpected {parsed.positionals[1]!r}"
                " (quote the task, or start with @template)"
            )
        if parsed.positionals and "--prompt" in parsed.values:
            raise ConfigurationError('give the task either as /run "task" or with --prompt, not both')
        if templated:
            assert first is not None
            prompt: str | None = self._expand(context, first, parsed.positionals[1:])
        else:
            prompt = parsed.get("--prompt") or first
        if prompt is None:
            raise ConfigurationError('/run requires a task: /run "task text"')
        agent = parsed.get("--agent") or self._server_default(context)
        if not _AGENT_NAME.fullmatch(agent):
            raise ConfigurationError(f"invalid agent name {agent!r}")
        try:
            timeout = int(parsed.values["--timeout"]) if "--timeout" in parsed.values else None
            tier = parsed.get("--fusion-tier")
            request = AgentRequest(
                project=context.require_project(), agent=agent, prompt=prompt, model=parsed.get("--model"),
                allow_all=parsed.has("--allow-all"), fusion_tier=FusionTier(tier) if tier is not None else None,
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
        if templated:
            shown = " ".join(prompt.split())
            output.secho(f"        {first}: {shown[:160]}{'...' if len(shown) > 160 else ''}", dim=True)
        follow_job(context, job.id, poll=parsed.has("--poll"))
