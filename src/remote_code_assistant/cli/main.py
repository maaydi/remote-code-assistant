"""Remote Code Assistant entry point and scriptable Git commands."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from shlex import join, quote
from typing import Annotated, Any

import typer
from typer.core import TyperCommand, TyperGroup, TyperOption

from remote_code_assistant import __version__
from remote_code_assistant.cli.common import deprecated, handle_errors, mask_secret, report_deprecations
from remote_code_assistant.cli.tokens import tokens_app
from remote_code_assistant.client.commands.doctor import run_standalone
from remote_code_assistant.client.shell import open_context, open_local_context, run_shell
from remote_code_assistant.config import (
    LOCAL_CONFIG_NAME,
    ProjectSettings,
    Settings,
    load_settings,
    render_toml,
    user_config_path,
    write_settings,
)
from remote_code_assistant.domain.exceptions import ConfigurationError
from remote_code_assistant.git import cmd as gitcmd
from remote_code_assistant.security.authentication import generate_token
from remote_code_assistant.server.cli import server


# Typer's parser context comes from Click or its vendored copy, depending on Typer's version.
def _reject_duplicate_options(command: TyperCommand | TyperGroup, ctx: Any, args: list[str]) -> None:
    if ctx.resilient_parsing:
        return
    _, _, order = command.make_parser(ctx).parse_args(args[:])
    seen: set[str] = set()
    for param in order:
        if not isinstance(param, TyperOption) or param.multiple or param.count:
            continue
        if param.name in seen:
            ctx.fail(f"duplicate option {param.opts[0]}")
        if param.name is not None:
            seen.add(param.name)


class UniqueOptionsCommand(TyperCommand):
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        _reject_duplicate_options(self, ctx, args)
        return super().parse_args(ctx, args)


class UniqueOptionsGroup(TyperGroup):
    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        _reject_duplicate_options(self, ctx, args)
        return super().parse_args(ctx, args)


app = typer.Typer(
    name="remote-code-assistant",
    cls=UniqueOptionsGroup,
    help="Remote Code Assistant: run a coding agent on a remote machine, then pull its changes locally.",
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)
app.command("server", cls=UniqueOptionsCommand)(server)
app.add_typer(tokens_app)


def _load(
    config: Path | None, overrides: Mapping[str, Mapping[str, Any]], seen: set[str] | None = None,
) -> Settings:
    settings = load_settings(config, overrides)
    report_deprecations(settings, seen)
    return settings


def _version(value: bool) -> None:
    if value:
        typer.echo(f"remote-code-assistant {__version__}")
        raise typer.Exit()


@app.callback()
@handle_errors
def main(
    ctx: typer.Context,
    version: Annotated[bool, typer.Option("--version", callback=_version, is_eager=True)] = False,
    config: Annotated[Path | None, typer.Option("--config", "-c", help="Configuration file.")] = None,
    server_url: Annotated[str | None, typer.Option("--server", help="Remote server URL.")] = None,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Corresponding local Git repository.")] = None,
    use: Annotated[
        str | None,
        typer.Option("--use", help="Server project to work on when it exposes several (see rca projects)."),
    ] = None,
    token: Annotated[str | None, typer.Option(help="Shared token; prefer RCA_TOKEN.")] = None,
    ca_cert: Annotated[Path | None, typer.Option("--ca-cert")] = None,
    insecure: Annotated[bool, typer.Option("--insecure", help="Disable TLS verification.")] = False,
    timeout: Annotated[float | None, typer.Option()] = None,
    plain: Annotated[bool, typer.Option("--plain", envvar="RCA_PLAIN", help="Use the plain prompt (no history/completion).")] = False,
) -> None:
    ctx.obj = {
        "config": config,
        "overrides": {
            "client": {
                "server_url": server_url, "project": project, "ca_cert": ca_cert,
                "verify_tls": False if insecure else None, "timeout": timeout, "use": use,
            },
            "security": {"token": token},
        },
    }
    if ctx.invoked_subcommand is None:
        run_shell(_load(config, ctx.obj["overrides"]), plain=plain)


@app.command("init", cls=UniqueOptionsCommand)
@handle_errors
def init(
    ctx: typer.Context,
    path: Annotated[Path | None, typer.Option("--path")] = None,
    local: Annotated[bool, typer.Option("--local", help="Write configuration in the current directory.")] = False,
    server_url: Annotated[str | None, typer.Option("--server-url")] = None,
    project: Annotated[Path | None, typer.Option("--project", "-p", help="Project path on this machine.")] = None,
    host: Annotated[str, typer.Option()] = "127.0.0.1",
    port: Annotated[int, typer.Option()] = 8765,
    token: Annotated[str | None, typer.Option(help="Shared server token; generated only for server setup.")] = None,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Create configuration. Use the same token on the server and client."""
    if path and local:
        raise ConfigurationError("--path and --local are mutually exclusive")
    target = path or (Path.cwd() / LOCAL_CONFIG_NAME if local else user_config_path())
    if target.exists() and not force:
        raise ConfigurationError(f"{target} already exists (use --force to overwrite)")
    seen: set[str] = set()
    settings = _load(ctx.obj["config"], ctx.obj["overrides"], seen)
    root = project.expanduser().resolve() if project else None
    client_url = server_url or settings.client.server_url
    secret = token or settings.token
    if client_url:
        if not secret:
            raise ConfigurationError("server token is not configured; use --token or RCA_TOKEN")
        settings = _load(ctx.obj["config"], {
            **ctx.obj["overrides"],
            "client": {
                **ctx.obj["overrides"]["client"],
                "server_url": client_url,
                "project": gitcmd.repo_root(root or settings.client.project or Path.cwd()),
            },
            "security": {"token": secret},
        }, seen)
        with open_context(settings) as context:
            typer.echo(f"Remote project: {context.require_project()}")
            typer.echo(f"Local project: {context.local_project}")
            chosen, clone, several = context.require_project(), context.local_project, len(context.projects) > 1
        if several:
            # A server with several projects: remember which project this clone is, so later commands find it
            # without --use (and a pull can never land in the wrong clone).
            entry = settings.projects.get(chosen) or ProjectSettings()
            entry.local_path = gitcmd.repo_root(clone)
            settings.projects[chosen] = entry
            settings.client.use = None
            typer.echo(f"Mapped project {chosen!r} to this clone ([projects.{chosen}] local_path).")
    else:
        secret = secret or generate_token()
        settings = _load(ctx.obj["config"], {
            **ctx.obj["overrides"],
            "server": {"host": host, "port": port, "project": root},
            "security": {"token": secret},
        }, seen)
    write_settings(target, settings)
    typer.secho(f"Wrote {target}", fg=typer.colors.GREEN)
    typer.echo("Use the same token on both machines (POSIX shell):")
    typer.echo(f"  export RCA_TOKEN={quote(secret)}")
    typer.echo("PowerShell:")
    escaped = secret.replace("'", "''")
    typer.echo(f"  $env:RCA_TOKEN = '{escaped}'")


def _selected_command(ctx: typer.Context, remote_project: str | None, line: str) -> None:
    settings = _load(ctx.obj["config"], ctx.obj["overrides"])
    with open_context(settings) as context:
        if remote_project is not None:
            deprecated("naming the remote project on a command", "rca --use PROJECT COMMAND")
            if remote_project != context.require_project():
                raise ConfigurationError(f"unknown remote project {remote_project!r}; use rca projects")
        context.registry.dispatch(line, context)


def _selected_local_command(ctx: typer.Context, line: str) -> None:
    settings = _load(ctx.obj["config"], ctx.obj["overrides"])
    with open_local_context(settings) as context:
        context.registry.dispatch(line, context)


def _flags(**enabled: bool) -> list[str]:
    """``dry_run=True`` -> ``--dry-run``; only the enabled ones."""
    return [f"--{name.replace('_', '-')}" for name, on in enabled.items() if on]


ProjectArgument = Annotated[
    str | None, typer.Argument(help="Deprecated: use the global --use NAME.", show_default=False),
]


@app.command("info", cls=UniqueOptionsCommand)
@handle_errors
def info(ctx: typer.Context) -> None:
    """Show the connection, versions, project and whether the server's agent is ready."""
    _selected_command(ctx, None, "/info")


@app.command("doctor", cls=UniqueOptionsCommand)
@handle_errors
def doctor(
    ctx: typer.Context,
    as_json: Annotated[bool, typer.Option("--json", help="Print the report as JSON.")] = False,
) -> None:
    """Check the connection, token, TLS, versions, local Git and the server's agent. Exit 1 on any failure."""
    # Not through the session: an unreachable server is something to report, not a reason to stop.
    run_standalone(_load(ctx.obj["config"], ctx.obj["overrides"]), as_json=as_json)


@app.command("projects", cls=UniqueOptionsCommand)
@handle_errors
def projects(ctx: typer.Context) -> None:
    """List the projects the server offers you and the local clone each is mapped to."""
    _selected_command(ctx, None, "/projects")


@app.command("use", cls=UniqueOptionsCommand)
@handle_errors
def use(ctx: typer.Context, project: Annotated[str | None, typer.Argument(help="Project name.")] = None) -> None:
    """Check that a project exists and which local clone it maps to. Other commands choose with `rca --use NAME`."""
    _selected_command(ctx, None, join(["/use", *([project] if project else [])]))


@app.command("status", cls=UniqueOptionsCommand)
@handle_errors
def status(
    ctx: typer.Context,
    remote_project: ProjectArgument = None,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
) -> None:
    """Show remote changes and whether each is already present locally."""
    _selected_command(ctx, remote_project, join(["/status", *_flags(no_untracked=not untracked)]))


@app.command("run", cls=UniqueOptionsCommand)
@handle_errors
def run_job(
    ctx: typer.Context,
    task: Annotated[
        list[str] | None,
        typer.Argument(help="Task for the agent (or use --prompt), or @template with key=value arguments."),
    ] = None,
    prompt: Annotated[str | None, typer.Option("--prompt", help="Task for the agent.")] = None,
    agent: Annotated[str | None, typer.Option("--agent", help="Agent to use; default: the server's default.")] = None,
    timeout: Annotated[int | None, typer.Option("--timeout")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    allow_all: Annotated[bool, typer.Option("--allow-all", help="Allow all Copilot tools, paths and URLs.")] = False,
    fusion_tier: Annotated[str | None, typer.Option("--fusion-tier", help="Fusion effort: standard, high or max.")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    idempotency_key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
    poll: Annotated[bool, typer.Option("--poll", help="Poll for output instead of a live stream.")] = False,
) -> None:
    """Start an agent job on the server and stream its output."""
    args = ["/run"]
    if task:
        args.extend(task)
    for option, value in (
        ("--prompt", prompt), ("--agent", agent), ("--timeout", timeout), ("--model", model),
        ("--fusion-tier", fusion_tier),
        ("--idempotency-key", idempotency_key),
    ):
        if value is not None:
            args.extend((option, str(value)))
    _selected_command(ctx, None, join([*args, *_flags(dry_run=dry_run, poll=poll, allow_all=allow_all)]))


@app.command("prompts", cls=UniqueOptionsCommand)
@handle_errors
def prompts(ctx: typer.Context) -> None:
    """List the task templates from the [prompts] section of your configuration."""
    _selected_command(ctx, None, "/prompts")


@app.command("jobs", cls=UniqueOptionsCommand)
@handle_errors
def jobs(ctx: typer.Context, job_id: Annotated[str | None, typer.Argument(help="Show one job.")] = None) -> None:
    """List agent jobs, or show one job's details."""
    _selected_command(ctx, None, join(["/jobs", *([job_id] if job_id else [])]))


@app.command("logs", cls=UniqueOptionsCommand)
@handle_errors
def logs(
    ctx: typer.Context,
    job_id: str,
    follow: Annotated[bool, typer.Option("--follow", help="Keep streaming until the job ends.")] = False,
    poll: Annotated[bool, typer.Option("--poll", help="With --follow: poll instead of a live stream.")] = False,
) -> None:
    """Replay a job's output."""
    _selected_command(ctx, None, join(["/logs", job_id, *_flags(follow=follow, poll=poll)]))


@app.command("cancel", cls=UniqueOptionsCommand)
@handle_errors
def cancel(ctx: typer.Context, job_id: str) -> None:
    """Ask the server to stop a running job."""
    _selected_command(ctx, None, join(["/cancel", job_id]))


@app.command("pull", cls=UniqueOptionsCommand)
@handle_errors
def pull(
    ctx: typer.Context,
    remote_project: ProjectArgument = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    force: Annotated[bool, typer.Option("--force")] = False,
    skip_conflicts: Annotated[bool, typer.Option("--skip-conflicts")] = False,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
    job: Annotated[str | None, typer.Option("--job", help="Pull only what this job changed.")] = None,
    to_branch: Annotated[str | None, typer.Option("--to-branch", help="Apply on a new local branch.")] = None,
    as_patch: Annotated[Path | None, typer.Option("--as-patch", help="Write a patch file; change nothing.")] = None,
) -> None:
    """Apply the remote changes to your LOCAL working tree."""
    flags = _flags(dry_run=dry_run, yes=yes, force=force, skip_conflicts=skip_conflicts, no_untracked=not untracked)
    for name, value in (("--job", job), ("--to-branch", to_branch), ("--as-patch", as_patch)):
        if value is not None:
            flags.extend((name, str(value)))
    _selected_command(ctx, remote_project, join(["/pull", *flags]))


@app.command("diff", cls=UniqueOptionsCommand)
@handle_errors
def diff(
    ctx: typer.Context,
    path: Annotated[str | None, typer.Argument(help="Limit to one file or directory.")] = None,
    remote: Annotated[bool, typer.Option("--remote", help="Show what the agent changed on the server instead.")] = False,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
) -> None:
    """Show, before pulling, what `rca pull` would change in your LOCAL files."""
    flags = _flags(remote=remote, no_untracked=not untracked)
    _selected_command(ctx, None, join(["/diff", *flags, *(["--", path] if path else [])]))


@app.command("undo", cls=UniqueOptionsCommand)
@handle_errors
def undo(
    ctx: typer.Context,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    force: Annotated[bool, typer.Option("--force")] = False,
) -> None:
    """Restore your LOCAL working tree to its state before the last pull."""
    _selected_command(ctx, None, join(["/undo", *_flags(dry_run=dry_run, yes=yes, force=force)]))


@app.command("commit", cls=UniqueOptionsCommand)
@handle_errors
def commit(
    ctx: typer.Context,
    message: Annotated[str, typer.Option("--message", "-m", help="Commit message.")],
    author: Annotated[str | None, typer.Option("--author", help='Commit identity, "Name <email>".')] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Commit, in your LOCAL clone, exactly the files the last pull wrote (hooks run; nothing is pushed)."""
    args = ["/commit", "--message", message]
    if author is not None:
        args.extend(("--author", author))
    _selected_local_command(ctx, join([*args, *_flags(yes=yes)]))


@app.command("checkpoint", cls=UniqueOptionsCommand)
@handle_errors
def checkpoint(
    ctx: typer.Context,
    message: Annotated[str, typer.Option("--message", "-m", help="Commit message.")],
    remote_project: ProjectArgument = None,
    author: Annotated[str | None, typer.Option("--author", help='Commit identity, "Name <email>".')] = None,
    no_verify: Annotated[bool, typer.Option("--no-verify", help="Skip the server's Git hooks.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
) -> None:
    """Commit already-pulled changes in the REMOTE server repository (no push)."""
    args = ["/checkpoint", "--message", message]
    if author is not None:
        args.extend(("--author", author))
    if no_verify:
        args.append("--no-verify")
    _selected_command(ctx, remote_project, join([*args, *_flags(yes=yes)]))


# ------------------------------------------------------ deprecated and reserved
# Hidden from --help. Each deprecated name dispatches the old slash command, so the registry prints
# the one deprecation line and applies the same rewrite as in the shell.
_ACCEPT_ANY_ARGS = {"allow_extra_args": True, "ignore_unknown_options": True}


@app.command("fetch", hidden=True, cls=UniqueOptionsCommand)
@handle_errors
def fetch(
    ctx: typer.Context,
    remote_project: ProjectArgument = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y")] = False,
    force: Annotated[bool, typer.Option("--force")] = False,
    skip_conflicts: Annotated[bool, typer.Option("--skip-conflicts")] = False,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked")] = True,
) -> None:
    """Deprecated: use `rca pull`."""
    flags = _flags(dry_run=dry_run, yes=yes, force=force, skip_conflicts=skip_conflicts, no_untracked=not untracked)
    _selected_command(ctx, remote_project, join(["/fetch", *flags]))


@app.command("copilot", hidden=True, cls=UniqueOptionsCommand)
@handle_errors
def copilot(
    ctx: typer.Context,
    prompt: Annotated[str, typer.Option("--prompt")],
    remote_project: Annotated[str | None, typer.Option("--project")] = None,
    timeout: Annotated[int | None, typer.Option("--timeout")] = None,
    model: Annotated[str | None, typer.Option("--model")] = None,
    allow_all: Annotated[bool, typer.Option("--allow-all")] = False,
    fusion_tier: Annotated[str | None, typer.Option("--fusion-tier")] = None,
    dry_run: Annotated[bool, typer.Option("--dry-run")] = False,
    idempotency_key: Annotated[str | None, typer.Option("--idempotency-key")] = None,
) -> None:
    """Deprecated: use `rca run --agent copilot`."""
    args = ["/copilot", "--prompt", prompt]
    for option, value in (
        ("--timeout", timeout), ("--model", model), ("--fusion-tier", fusion_tier),
        ("--idempotency-key", idempotency_key),
    ):
        if value is not None:
            args.extend((option, str(value)))
    _selected_command(ctx, remote_project, join([*args, *_flags(dry_run=dry_run, allow_all=allow_all)]))


@app.command("job", hidden=True, cls=UniqueOptionsCommand)
@handle_errors
def job(ctx: typer.Context, job_id: str) -> None:
    """Deprecated: use `rca logs ID --follow`."""
    _selected_command(ctx, None, join(["/job", job_id]))


@app.command("config", cls=UniqueOptionsCommand)
@handle_errors
def config_show(
    ctx: typer.Context,
    show_token: Annotated[bool, typer.Option("--show-token")] = False,
) -> None:
    """Show effective configuration, masking the token by default."""
    settings = _load(ctx.obj["config"], ctx.obj["overrides"])
    data = settings.model_dump(mode="json")
    data["security"]["token"] = settings.token if show_token else mask_secret(settings.token)
    typer.echo(f"# Configuration file: {settings.config_file or '(none found)'}")
    typer.echo(render_toml(data))


def run() -> None:
    app()
