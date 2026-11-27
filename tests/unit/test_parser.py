import pytest

from remote_code_assistant.client.commands.parser import flag, option, parse
from remote_code_assistant.domain.exceptions import ConfigurationError

SPECS = [option("--message", "-m"), option("--author"), flag("--yes", "-y")]


def test_values_flags_and_aliases_are_canonicalised():
    parsed = parse("/x", ["-m", "hello world", "-y", "--author", "A <a@b.c>"], SPECS)
    assert parsed.get("--message") == "hello world"
    assert parsed.get("--author") == "A <a@b.c>"
    assert parsed.has("--yes") and not parsed.has("--message")
    assert parsed.positionals == []


def test_defaults_and_absent_options():
    parsed = parse("/x", [], SPECS)
    assert parsed.get("--message") is None and parsed.get("--message", "d") == "d"
    assert not parsed.has("--yes")


def test_value_may_look_like_an_option():
    assert parse("/x", ["-m", "--yes"], SPECS).get("--message") == "--yes"


@pytest.mark.parametrize("arguments, message", [
    (["--nope"], "unknown option --nope for /x"),
    (["-z"], "unknown option -z"),
    (["-m", "a", "--message", "b"], "duplicate option --message"),
    (["-y", "--yes"], "duplicate option --yes"),
    (["--author"], "--author requires a value"),
    (["a", "b"], "takes at most 1 argument; unexpected 'b'"),
])
def test_errors_are_explicit(arguments, message):
    with pytest.raises(ConfigurationError, match=message):
        parse("/x", arguments, SPECS, positionals=1)


def test_no_positionals_allowed_by_default():
    with pytest.raises(ConfigurationError, match="takes no arguments; unexpected 'a'"):
        parse("/x", ["a"])


def test_positionals_and_the_double_dash_terminator():
    parsed = parse("/x", ["--yes", "--", "-leading dash", "--looks-like-option"], SPECS, positionals=2)
    assert parsed.has("--yes")
    assert parsed.positionals == ["-leading dash", "--looks-like-option"]
    assert parse("/x", ["-"], SPECS, positionals=1).positionals == ["-"]
