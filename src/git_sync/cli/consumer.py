"""Consumer-side commands: `consumer`, `pull` and `status`."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any

import typer

from git_sync import gitcmd
from git_sync.cli.common import handle_errors, human_size, url_is_plaintext_remote, warn
from git_sync.config.settings import Settings, load_settings, update_config_file, user_config_path
from git_sync.consumer.client import ProducerClient
from git_sync.consumer.service import ConsumerService, SyncPlan, SyncResult
from git_sync.domain.enums import ConflictStrategy, FileOperation
from git_sync.domain.exceptions import ConfigurationError, ConflictError
from git_sync.domain.models import ChangeSummary, FileChangeSummary, SkippedFile

ProjectOpt = Annotated[Path | None, typer.Option("--project", "-p", help="Local Git project (default: current directory).")]
ProducerOpt = Annotated[str | None, typer.Option("--producer", help="Producer URL, e.g. http://192.168.1.100:8765.")]
TokenOpt = Annotated[str | None, typer.Option("--token", help="Shared bearer token. Prefer GIT_SYNC_TOKEN or the config file.")]
ConfigOpt = Annotated[Path | None, typer.Option("--config", "-c", help="Configuration file.")]
CaCertOpt = Annotated[Path | None, typer.Option("--ca-cert", help="CA bundle used to verify an HTTPS producer.")]
InsecureOpt = Annotated[bool, typer.Option("--insecure", help="Disable TLS certificate verification (not recommended).")]
TimeoutOpt = Annotated[float | None, typer.Option("--timeout", help="HTTP timeout in seconds.")]

consumer_app = typer.Typer(
    help="Consumer commands (run on the machine that receives the changes).",
    invoke_without_command=True,
    no_args_is_help=False,
)


# ---------------------------------------------------------------- settings
def _overrides(project: Path | None, producer: str | None, token: str | None,
               ca_cert: Path | None, insecure: bool, timeout: float | None) -> dict[str, dict[str, Any]]:
    return {
        "consumer": {
            "project": project, "producer_url": producer, "ca_cert": ca_cert,
            "verify_tls": False if insecure else None, "timeout": timeout,
        },
        "security": {"token": token},
    }


def _settings(ctx: typer.Context, config: Path | None, own: dict[str, dict[str, Any]]) -> Settings:
    """Merge options given on `git-sync consumer ...` (parent) with the subcommand's own."""
    parent: dict[str, Any] = ctx.obj or {}
    merged: dict[str, dict[str, Any]] = {}
    for layer in (parent.get("overrides", {}), own):
        for section, values in layer.items():
            merged.setdefault(section, {}).update({k: v for k, v in values.items() if v is not None})
    return load_settings(config or parent.get("config"), merged)


def _client(settings: Settings) -> ProducerClient:
    cs = settings.consumer
    if not cs.producer_url:
        raise ConfigurationError(
            "producer URL is not configured; use --producer, GIT_SYNC_PRODUCER_URL or `git-sync consumer --producer URL`"
        )
    if url_is_plaintext_remote(cs.producer_url):
        warn("connecting over plain HTTP; use HTTPS or a trusted network/SSH tunnel.")
    if not cs.verify_tls:
        warn("TLS certificate verification is disabled.")
    verify: bool | str = str(cs.ca_cert) if cs.ca_cert else cs.verify_tls
    return ProducerClient(cs.producer_url, settings.token, timeout=cs.timeout, verify=verify)


def _project(settings: Settings) -> Path:
    return (settings.consumer.project or Path.cwd()).expanduser()


# --------------------------------------------------------------- rendering
def _line(change: FileChangeSummary) -> str:
    return f"{change.operation.code}  {change.display}"


def _render_skipped(skipped: list[SkippedFile]) -> None:
    if skipped:
        typer.secho("\nNot transferred by the producer:", fg=typer.colors.YELLOW)
        for item in skipped:
            typer.echo(f"!  {item.path}  ({item.reason})")


def render_summary(summary: ChangeSummary, url: str, *, label: str = "Producer") -> None:
    repo = summary.repository
    head = f" @ {repo.head[:10]}" if repo.head else ""
    typer.echo(f"{label} {url}: repository {repo.name!r}, branch {repo.branch or '(detached)'}{head}\n")
    if not summary.files:
        typer.echo("No pending changes.")
    for change in summary.files:
        typer.echo(_line(change))
    _render_skipped(summary.skipped)
    if summary.files:
        typer.echo(f"\nTotal: {len(summary.files)} files ({human_size(summary.total_size)})")


def render_plan(plan: SyncPlan, *, source: str = "producer") -> None:
    for message in plan.warnings:
        warn(message)
    typer.echo(f"Changes available from {source}:\n")
    for ev in plan.evaluations:
        text = _line(ev.change)
        if ev.conflicts:
            reasons = "; ".join(f"{c.path}: {c.reason}" for c in ev.conflicts)
            typer.secho(f"{text}    [CONFLICT: {reasons}]", fg=typer.colors.RED)
        elif ev.up_to_date:
            typer.secho(f"{text}    [already up to date]", dim=True)
        else:
            typer.echo(text)
    _render_skipped(plan.change_set.skipped)
    typer.echo(f"\nTotal: {len(plan.evaluations)} files ({human_size(plan.change_set.total_size)})")


def render_result(result: SyncResult) -> None:
    counts = result.counts()
    typer.secho(f"\nSuccessfully synchronized {len(result.applied)} files.\n", fg=typer.colors.GREEN)
    labels = [("Modified", FileOperation.MODIFIED), ("Added", FileOperation.ADDED),
              ("Deleted", FileOperation.DELETED), ("Renamed", FileOperation.RENAMED)]
    if counts[FileOperation.COPIED]:
        labels.append(("Copied", FileOperation.COPIED))
    for label, op in labels:
        typer.echo(f"{label + ':':<10}{counts[op]}")
    if result.up_to_date:
        typer.echo(f"Already up to date: {len(result.up_to_date)}")
    if result.skipped_conflicts:
        typer.secho(f"Skipped (conflicts): {len(result.skipped_conflicts)}", fg=typer.colors.YELLOW)
        for conflict in result.skipped_conflicts:
            typer.echo(f"   {conflict.path}: {conflict.reason}")
    if result.overwritten_conflicts:
        typer.secho(f"Overwritten local modifications: {len(result.overwritten_conflicts)}", fg=typer.colors.YELLOW)
    for message in result.warnings:
        warn(message)
    if result.backup_dir:
        typer.echo(f"\nBackup of replaced files: {result.backup_dir}")
    typer.echo("\nYour local Git working tree is ready for review.")


# ---------------------------------------------------------------- commands
@consumer_app.callback(invoke_without_command=True)
@handle_errors
def consumer(
    ctx: typer.Context,
    project: ProjectOpt = None,
    producer: ProducerOpt = None,
    token: TokenOpt = None,
    config: ConfigOpt = None,
    ca_cert: CaCertOpt = None,
    insecure: InsecureOpt = False,
    timeout: TimeoutOpt = None,
    save: Annotated[bool, typer.Option("--save/--no-save", help="Remember producer URL and project for later `git-sync pull`.")] = True,
) -> None:
    """Connect to a producer. Without a subcommand: verify the connection and remember it."""
    resolved_project = project.expanduser().resolve() if project else None
    overrides = _overrides(resolved_project, producer, token, ca_cert, insecure, timeout)
    ctx.obj = {"config": config, "overrides": overrides}
    if ctx.invoked_subcommand is not None:
        return

    settings = _settings(ctx, config, {})
    service_root = gitcmd.repo_root(_project(settings))
    with _client(settings) as client:
        health = client.health()
        summary = client.status()
    typer.secho(f"Connected to git-sync producer {health.version} at {settings.consumer.producer_url}",
                fg=typer.colors.GREEN)
    typer.echo(f"Local project: {service_root}")
    typer.echo(f"Pending changes on producer: {len(summary.files)}")

    if save:
        target = settings.config_file or user_config_path()
        update_config_file(
            target,
            {
                "consumer": {"producer_url": settings.consumer.producer_url, "project": str(service_root)},
                "security": {"token": token},  # only persisted when given explicitly
            },
        )
        typer.echo(f"Saved consumer settings to {target}")
    typer.echo("\nRun `git-sync pull` to review and apply the changes.")


@handle_errors
def pull(
    ctx: typer.Context,
    project: ProjectOpt = None,
    producer: ProducerOpt = None,
    token: TokenOpt = None,
    config: ConfigOpt = None,
    ca_cert: CaCertOpt = None,
    insecure: InsecureOpt = False,
    timeout: TimeoutOpt = None,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="Show what would change without writing anything.")] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Apply without asking for confirmation.")] = False,
    force: Annotated[bool, typer.Option("--force", help="Overwrite conflicting local modifications (a backup is kept).")] = False,
    skip_conflicts: Annotated[bool, typer.Option("--skip-conflicts", help="Apply non-conflicting changes, leave conflicting files untouched.")] = False,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked", help="Include untracked files from the producer.")] = True,
) -> None:
    """Fetch pending changes from the producer, preview them and apply them locally."""
    if force and skip_conflicts:
        raise ConfigurationError("--force and --skip-conflicts are mutually exclusive")
    strategy = (ConflictStrategy.FORCE if force
                else ConflictStrategy.SKIP if skip_conflicts else ConflictStrategy.ABORT)
    project = project.expanduser().resolve() if project else None
    settings = _settings(ctx, config, _overrides(project, producer, token, ca_cert, insecure, timeout))

    with _client(settings) as client:
        service = ConsumerService(_project(settings), client)
        fetch_and_apply(
            service, strategy=strategy, dry_run=dry_run, yes=yes, include_untracked=untracked,
        )


def fetch_and_apply(
    service: ConsumerService,
    *,
    strategy: ConflictStrategy = ConflictStrategy.ABORT,
    dry_run: bool = False,
    yes: bool = False,
    include_untracked: bool = True,
    source: str = "producer",
) -> None:
    """Shared preview, confirmation and application flow for both CLI interfaces."""
    change_set = service.fetch(include_untracked=include_untracked)
    plan = service.prepare(change_set)

    if not plan.evaluations:
        typer.echo(f"No pending changes on the {source}.")
        _render_skipped(change_set.skipped)
        return
    render_plan(plan, source=source)

    conflicts = plan.conflicts
    if dry_run:
        typer.echo("\nDry run: no files were changed.")
        if conflicts:
            typer.echo(f"{len(conflicts)} conflict(s) would block a normal pull "
                       "(use --skip-conflicts or --force).")
        return
    if len(plan.up_to_date) == len(plan.evaluations):
        typer.echo("\nLocal project is already up to date.")
        return
    if conflicts and strategy is ConflictStrategy.ABORT:
        typer.secho(
            "\nNothing was applied: local modifications would be overwritten. Commit or stash them, "
            "or re-run with --skip-conflicts (apply the rest) or --force (overwrite, backup kept).",
            fg=typer.colors.RED, err=True,
        )
        raise ConflictError(conflicts)
    if conflicts and strategy is ConflictStrategy.FORCE:
        warn(f"--force will OVERWRITE {len(conflicts)} locally modified file(s); "
             "originals are kept in the backup directory.")
    if not yes and not typer.confirm("\nApply these changes?", default=False):
        typer.echo("Aborted. No files were changed.")
        raise typer.Exit(1)

    render_result(service.apply(plan, strategy))


@handle_errors
def status(
    ctx: typer.Context,
    producer: ProducerOpt = None,
    token: TokenOpt = None,
    config: ConfigOpt = None,
    ca_cert: CaCertOpt = None,
    insecure: InsecureOpt = False,
    timeout: TimeoutOpt = None,
    untracked: Annotated[bool, typer.Option("--untracked/--no-untracked", help="Include untracked files.")] = True,
) -> None:
    """Show the changes currently pending on the producer (nothing is transferred)."""
    settings = _settings(ctx, config, _overrides(None, producer, token, ca_cert, insecure, timeout))
    with _client(settings) as client:
        summary = client.status(include_untracked=untracked)
    render_summary(summary, settings.consumer.producer_url or "")


consumer_app.command("pull")(pull)
consumer_app.command("status")(status)
