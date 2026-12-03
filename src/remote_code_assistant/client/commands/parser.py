"""One option parser for every slash command (``rca <command>`` builds the same line, so it shares it)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from remote_code_assistant.domain.exceptions import ConfigurationError


@dataclass(frozen=True)
class Opt:
    """One accepted option. ``names[0]`` is the canonical name; later names are aliases (``-m``)."""

    names: tuple[str, ...]
    flag: bool = False  # True: takes no value

    @property
    def name(self) -> str:
        return self.names[0]


def flag(*names: str) -> Opt:
    return Opt(names, flag=True)


def option(*names: str) -> Opt:
    return Opt(names)


@dataclass
class Parsed:
    values: dict[str, str] = field(default_factory=dict)
    flags: set[str] = field(default_factory=set)
    positionals: list[str] = field(default_factory=list)

    def get(self, name: str, default: str | None = None) -> str | None:
        return self.values.get(name, default)

    def has(self, name: str) -> bool:
        return name in self.flags


def parse(
    command: str, arguments: Sequence[str], specs: Iterable[Opt] = (), *, positionals: int | None = 0,
) -> Parsed:
    """Parse ``arguments`` of ``command``.

    Rejects unknown options, repeated options and options missing their value, and allows at most
    ``positionals`` bare arguments (``None``: any number, for commands that check them themselves).
    A ``--`` ends option parsing, so a prompt may start with ``-``.
    """
    by_name = {alias: spec for spec in specs for alias in spec.names}
    parsed = Parsed()
    only_positionals = False
    index = 0
    while index < len(arguments):
        item = arguments[index]
        index += 1
        if only_positionals or not item.startswith("-") or item == "-":
            parsed.positionals.append(item)
            continue
        if item == "--":
            only_positionals = True
            continue
        spec = by_name.get(item)
        if spec is None:
            raise ConfigurationError(f"unknown option {item} for {command}; see /help {command.lstrip('/')}")
        if spec.name in parsed.values or spec.name in parsed.flags:
            raise ConfigurationError(f"duplicate option {spec.name} for {command}")
        if spec.flag:
            parsed.flags.add(spec.name)
            continue
        if index >= len(arguments):
            raise ConfigurationError(f"{item} requires a value")
        parsed.values[spec.name] = arguments[index]
        index += 1
    if positionals is not None and len(parsed.positionals) > positionals:
        extra = parsed.positionals[positionals]
        noun = "arguments" if positionals != 1 else "argument"
        expected = f"takes at most {positionals} {noun}" if positionals else "takes no arguments"
        raise ConfigurationError(f"{command} {expected}; unexpected {extra!r}")
    return parsed
