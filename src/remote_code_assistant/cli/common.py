"""Helpers shared by CLI commands."""

from __future__ import annotations

import functools
import ipaddress
from collections.abc import Callable
from typing import TYPE_CHECKING, ParamSpec, TypeVar
from urllib.parse import urlparse

import typer

from remote_code_assistant.cli import output
from remote_code_assistant.domain.exceptions import EXIT_INTERRUPTED, RcaError

if TYPE_CHECKING:
    from remote_code_assistant.config import Settings

P = ParamSpec("P")
R = TypeVar("R")


def handle_errors(func: Callable[P, R]) -> Callable[P, R]:
    """Convert domain errors into a readable message and a stable exit code."""

    @functools.wraps(func)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            return func(*args, **kwargs)
        except RcaError as exc:
            error(str(exc))
            raise typer.Exit(exc.exit_code) from exc
        except KeyboardInterrupt as exc:
            output.secho("Interrupted.", err=True)
            raise typer.Exit(EXIT_INTERRUPTED) from exc

    return wrapper


def error(message: str) -> None:
    output.secho(f"Error: {message}", fg=typer.colors.RED, err=True)


def warn(message: str) -> None:
    output.secho(f"Warning: {message}", fg=typer.colors.YELLOW, err=True)


def deprecated(old: str, new: str) -> None:
    """The single yellow line printed (on stderr) when a deprecated command is used."""
    output.secho(f"{old} is deprecated; use {new}", fg=typer.colors.YELLOW, err=True)


def report_deprecations(settings: Settings, seen: set[str] | None = None) -> None:
    """Print each legacy-configuration notice once (``seen`` spans several loads of one command)."""
    seen = set() if seen is None else seen
    for message in settings.deprecations:
        if message not in seen:
            seen.add(message)
            warn(message)


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def url_is_plaintext_remote(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "http" and not is_loopback(parsed.hostname)


def human_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def mask_secret(value: str | None) -> str:
    if not value:
        return "(not set)"
    return value[:4] + "*" * 8 if len(value) > 8 else "********"
