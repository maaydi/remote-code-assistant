"""Remote Code Assistant: drive a remote coding agent and pull its Git changes locally."""

from importlib.metadata import PackageNotFoundError, version

try:
    # Single source of truth: `version` in pyproject.toml, via the installed package metadata.
    __version__ = version("remote-code-assistant")
except PackageNotFoundError:  # running from a source tree that was never installed
    __version__ = "0+unknown"
