import io
import sys

import pytest
import typer

from remote_code_assistant.cli import output
from remote_code_assistant.cli.common import deprecated, error, warn

ESCAPE = "\x1b["


class FakeTerminal(io.StringIO):
    def isatty(self):
        return True


def use_terminal(monkeypatch):
    """Route output to a fake terminal. Call inside the test: pytest re-points sys.stdout per phase."""
    stream = FakeTerminal()
    monkeypatch.setattr(sys, "stdout", stream)
    monkeypatch.setattr(sys, "stderr", stream)
    return stream


def test_colors_appear_on_a_terminal(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    terminal = use_terminal(monkeypatch)
    output.say(output.REMOTE, "hello", fg=typer.colors.GREEN)
    output.say(output.LOCAL, "world")
    text = terminal.getvalue()
    assert ESCAPE in text
    assert text.count("[remote]") == 1 and text.count("[local]") == 1


@pytest.mark.parametrize("value", ["1", "yes", "anything-non-empty"])
def test_no_color_disables_every_escape_code_even_on_a_terminal(monkeypatch, value):
    monkeypatch.setenv("NO_COLOR", value)
    terminal = use_terminal(monkeypatch)
    output.say(output.REMOTE, "hello", fg=typer.colors.GREEN)
    output.ok(output.LOCAL, "done")
    output.secho("bold", bold=True, dim=True)
    error("bad")
    warn("careful")
    deprecated("/old", "/new")
    text = terminal.getvalue()
    assert ESCAPE not in text
    assert "[remote] hello" in text and "[local] done" in text
    assert "Error: bad" in text and "Warning: careful" in text and "/old is deprecated; use /new" in text


def test_empty_no_color_is_ignored(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "")  # the NO_COLOR convention: only a non-empty value counts
    terminal = use_terminal(monkeypatch)
    output.say(output.REMOTE, "hello")
    assert ESCAPE in terminal.getvalue()


def test_no_escape_codes_when_not_a_terminal(capsys, monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    output.say(output.REMOTE, "hello", fg=typer.colors.GREEN)
    error("bad")
    deprecated("/old", "/new")
    captured = capsys.readouterr()
    assert ESCAPE not in captured.out + captured.err
    assert captured.out == "[remote] hello\n"
    assert captured.err == "Error: bad\n/old is deprecated; use /new\n"


def test_deprecation_goes_to_stderr_so_scripts_can_parse_stdout(capsys):
    deprecated("/fetch", "/pull")
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == "/fetch is deprecated; use /pull\n"


def test_confirm_defaults_to_no_and_shows_the_question(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert output.confirm("Apply 5 change(s) to your LOCAL working tree?") is False
    assert "Apply 5 change(s) to your LOCAL working tree? [y/N]:" in capsys.readouterr().out


class AsciiConsole(io.StringIO):
    encoding = "ascii"


def test_status_marks_use_symbols_where_the_console_can_show_them(capsys):
    assert [output.status_mark(s) for s in ("ok", "warn", "fail", "skip")] == ["✓", "!", "✗", "-"]


def test_status_marks_fall_back_to_plain_letters_on_a_narrow_console(monkeypatch):
    monkeypatch.setattr(sys, "stdout", AsciiConsole())
    assert [output.status_mark(s) for s in ("ok", "warn", "fail", "skip")] == ["ok", "!!", "XX", "--"]


def test_doctor_report_has_no_escape_codes_under_no_color(monkeypatch):
    from remote_code_assistant.client.commands.doctor import render
    from remote_code_assistant.client.doctor import Check, DoctorReport

    monkeypatch.setenv("NO_COLOR", "1")
    terminal = use_terminal(monkeypatch)
    report = DoctorReport(
        checks=[
            Check("server", "Server reachable", "ok", "fine"),
            Check("tls", "Transport security", "warn", "plain HTTP", "use HTTPS"),
            Check("agent", "Agent", "fail", "not ready", "start Docker"),
            Check("token", "Token accepted", "skip", "skipped: server not reachable"),
        ],
        client_version="2.0.0", server_url="http://x",
    )
    render(report, as_json=False)
    text = terminal.getvalue()
    assert ESCAPE not in text
    assert text.count("Fix:") == 2 and "1 ok" in text and "1 warning(s)" in text and "1 failed" in text
