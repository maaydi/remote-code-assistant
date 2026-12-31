"""Comfortable terminal for the REPL: history, completion, multi-line prompts and a status toolbar.

Needs ``prompt_toolkit`` (``pip install remote-code-assistant[tui]``). Without it, or when the terminal is not
interactive, the shell keeps using plain ``input()``; nothing else changes.
"""

from __future__ import annotations

import os
import shlex
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from prompt_toolkit import PromptSession
from prompt_toolkit.application import get_app
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.completion import CompleteEvent, Completer, Completion
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.history import FileHistory, History, InMemoryHistory
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.styles import Style

from remote_code_assistant.cli import output
from remote_code_assistant.client.commands.jobs import TERMINAL, short_id
from remote_code_assistant.client.context import CommandContext
from remote_code_assistant.config.paths import config_home
from remote_code_assistant.domain.exceptions import RcaError, ServerNotFoundError
from remote_code_assistant.models import JobResponse

HISTORY_ENV_OFF = "RCA_NO_HISTORY"
REFRESH_SECONDS = 3.0
MAX_HISTORY_LINES = 1000

STYLE = Style.from_dict({
    "prompt": "ansicyan bold",
    "bottom-toolbar": "noreverse bg:#303030 #b0b0b0",
    "bottom-toolbar.busy": "noreverse bg:#303030 #ffd75f",
    "bottom-toolbar.off": "noreverse bg:#303030 #ff5f5f",
})


# ------------------------------------------------------------ line editing
def needs_continuation(text: str) -> bool:
    """True while the entry is unfinished: it ends in a ``\\`` or has an open quote. Enter then adds a line."""
    trailing = len(text) - len(text.rstrip("\\"))
    if trailing % 2 == 1:
        return True
    try:
        shlex.split(text)
    except ValueError:
        return True
    return False


def submission(text: str) -> str:
    """The command line to run: backslash-newline joins lines like a shell does; other newlines stay."""
    return text.replace("\\\r\n", "").replace("\\\n", "").strip()


# ------------------------------------------------------- server activity
class Activity:
    """What the server is doing, refreshed in the background for the toolbar and for job-ID completion."""

    def __init__(self, context: CommandContext) -> None:
        self.context = context
        self.jobs: list[JobResponse] = []
        self.reachable = True
        self._project = context.project
        self._execution_enabled: bool | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> JobResponse | None:
        return next((job for job in self.jobs if job.status not in TERMINAL), None)

    @property
    def execution_disabled(self) -> bool:
        return self._project == self.context.project and self._execution_enabled is False

    def _check_execution(self, project: str | None) -> bool:
        capabilities = self.context.capabilities
        if capabilities is None or capabilities.project != project:
            try:
                capabilities = self.context.connection.capabilities()
            except ServerNotFoundError:
                return True  # Older servers may support jobs without advertising capabilities.
        return any(agent.enabled for agent in capabilities.agents)

    def refresh(self) -> None:
        project = self.context.project
        if project != self._project:
            self._project = project
            self._execution_enabled = None
            self.jobs = []
        try:
            if project is None:  # jobs and agents are per project: only check that the server answers
                self.context.connection.health()
                self.jobs = []
                self.reachable = True
                return
            if self._execution_enabled is None:
                enabled = self._check_execution(project)
                if project != self.context.project:
                    return
                self._execution_enabled = enabled
            if self._execution_enabled:
                jobs = self.context.connection.jobs().jobs
                if project == self.context.project:
                    self.jobs = jobs
            else:
                self.context.connection.health()
        except RcaError:
            if project == self.context.project:
                self.reachable = False
        else:
            if project == self.context.project:
                self.reachable = True

    def start(self, interval: float = REFRESH_SECONDS) -> None:
        def loop() -> None:
            self.refresh()
            while not self._stop.wait(interval):
                self.refresh()

        self._thread = threading.Thread(target=loop, name="rca-activity", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()


# ------------------------------------------------------------- completion
def _first_sentence(text: str) -> str:
    _, _, rest = text.partition(" - ")
    return rest.split(". ")[0].rstrip(".")[:70] if rest else ""


class RcaCompleter(Completer):
    """Command names, ``--options`` of the command being typed, job IDs and the project name."""

    def __init__(self, context: CommandContext, activity: Activity) -> None:
        self.context = context
        self.activity = activity

    def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterator[Completion]:
        text = document.text_before_cursor
        if not text.startswith("/") or "\n" in text:
            return
        registry = self.context.registry
        if " " not in text:
            for command in registry.commands:
                name = command.command()
                if not command.hidden() and name.startswith(text):
                    yield Completion(name, start_position=-len(text), display_meta=_first_sentence(command.documentation()))
            return
        resolved = registry.find(text.split()[0])
        if resolved is None:
            return
        word = document.get_word_before_cursor(WORD=True)
        words = text.split()
        previous = words[-2] if word and len(words) >= 2 else (words[-1] if not word and words else "")
        if previous == "--job":
            for job in self.activity.jobs:
                if short_id(job.id).startswith(word):
                    yield Completion(short_id(job.id), start_position=-len(word), display_meta=job.status)
            return
        if previous == "--agent":
            caps = self.context.capabilities
            agent_candidates = (
                [(a.name, "agent") for a in caps.agents if a.enabled]
                if caps is not None
                else [("copilot", "agent"), ("claude", "agent")]
            )
            for name, meta in agent_candidates:
                if name.startswith(word):
                    yield Completion(name, start_position=-len(word), display_meta=meta)
            return
        if word.startswith("-"):
            for option in resolved.options():
                if option.startswith(word):
                    yield Completion(option, start_position=-len(word))
            return
        kind = resolved.completes()
        candidates: Iterable[tuple[str, str]] = ()
        if kind == "job":
            candidates = ((short_id(job.id), job.status) for job in self.activity.jobs)
        elif kind == "project":
            names = self.context.projects or ([self.context.project] if self.context.project else [])
            back = [("-", f"back to {self.context.previous_project}")] if self.context.previous_project else []
            candidates = [*((name, "project") for name in names), *back]
        elif kind == "command":
            candidates = ((name.lstrip("/"), "") for name in registry.visible_names())
        elif kind == "template" and word.startswith("@"):
            candidates = ((f"@{name}", "template") for name in sorted(self.context.prompts))
        for value, meta in candidates:
            if value.startswith(word):
                yield Completion(value, start_position=-len(word), display_meta=meta)


# ----------------------------------------------------------------- session
def history_path() -> Path | None:
    """Where the prompt history lives, or None when the user opted out with ``RCA_NO_HISTORY``."""
    if os.environ.get(HISTORY_ENV_OFF):
        return None
    return config_home() / "remote-code-assistant" / "history"


def _history() -> History:
    path = history_path()
    if path is None:
        return InMemoryHistory()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch(mode=0o600)
        else:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            if len(lines) > MAX_HISTORY_LINES * 3:  # an entry is about three lines; keep the newest
                path.write_text("".join(lines[-MAX_HISTORY_LINES * 3:]), encoding="utf-8")
    except OSError:
        return InMemoryHistory()
    return FileHistory(str(path))


def _key_bindings() -> KeyBindings:
    bindings = KeyBindings()

    @bindings.add("enter")
    def submit_or_continue(event: KeyPressEvent) -> None:
        buffer = event.current_buffer
        if needs_continuation(buffer.text):
            buffer.insert_text("\n")
        else:
            buffer.validate_and_handle()

    @bindings.add("escape", "enter")
    @bindings.add("c-j")
    def new_line(event: KeyPressEvent) -> None:
        event.current_buffer.insert_text("\n")

    return bindings


def toolbar(context: CommandContext, activity: Activity) -> FormattedText:
    dot = output.separator()
    server = context.connection.base_url
    typed = get_app().current_buffer.text
    if typed and needs_continuation(typed):
        return FormattedText(
            [("class:bottom-toolbar.busy", " continuing: close the quote or finish the line; Ctrl+C cancels it ")]
        )
    parts = [f" {context.project or 'no project'}", server]
    style = "class:bottom-toolbar"
    job = activity.running
    if not activity.reachable:
        parts.append("server not answering")
        style = "class:bottom-toolbar.off"
    elif activity.execution_disabled:
        parts.append("agent execution disabled")
    elif job is not None:
        parts.append(f"job {short_id(job.id)} {job.status}")
        style = "class:bottom-toolbar.busy"
    else:
        parts.append("no job running")
    return FormattedText([(style, dot.join(parts) + " ")])


class TuiReader:
    """Reads command lines with history, completion, multi-line editing and a toolbar."""

    def __init__(self, context: CommandContext, *, pt_input: Any = None, pt_output: Any = None) -> None:
        self.context = context
        self.activity = Activity(context)
        self.session: PromptSession[str] = PromptSession(
            history=_history(),
            auto_suggest=AutoSuggestFromHistory(),
            completer=RcaCompleter(context, self.activity),
            complete_while_typing=False,  # Tab completes; nothing runs against the server per keystroke
            key_bindings=_key_bindings(),
            bottom_toolbar=lambda: toolbar(context, self.activity),
            refresh_interval=REFRESH_SECONDS,
            style=STYLE,
            prompt_continuation=lambda width, line_number, wrap_count: "... ".rjust(width),
            enable_history_search=True,
            input=pt_input,
            output=pt_output,
        )

    def start(self) -> None:
        self.activity.start()

    def read(self, prompt: str) -> str:
        return submission(self.session.prompt([("class:prompt", prompt)]))

    def close(self) -> None:
        self.activity.stop()
