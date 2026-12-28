"""What an old agent's files say, as plain values: nothing here opens a file.

The row formats are not described here. `base.lm.harness` already reads the records of both CLIs into
one vocabulary for Meiva's own timelines, and this module only picks from those entries.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.claude.transcript.parse import ParseState, parse_row
from base.lm.harness.codex.transcript.rollout import RolloutReader
from base.lm.harness.session.transcript.entries import (
    MAIN_RECORD,
    Anomaly,
    AnyEntry,
    HumanInput,
    Interrupt,
    ToolCall,
)

# A preference or a correction is a sentence or two. A longer message is a task brief or a paste.
MAX_MESSAGE_CHARS = 600
# A longer command is an inline script, and nobody repeats one by hand.
MAX_COMMAND_CHARS = 200

_SHELL_TOOLS = frozenset({"Bash", "command"})
_PREFERENCE_WORDING = re.compile(
    r"\b(?:always|never|don'?t|do not|stop|instead|prefer|remember|from now on|next time|must"
    + r"|should(?:n'?t| not)|wrong|not what|I (?:said|told|asked|meant)|again|make sure)\b",
    re.IGNORECASE,
)


class Signal(StrEnum):
    """Why a message was kept, strongest first."""

    AFTER_INTERRUPT = "after-interrupt"
    PREFERENCE_WORDING = "preference-wording"
    # Needs no English: anything a person added once the work had started.
    FOLLOW_UP = "follow-up"


@dataclass(frozen=True, slots=True)
class PersonMessage:
    text: str
    signal: Signal


@dataclass(frozen=True, slots=True)
class SessionFacts:
    project: str | None
    messages: tuple[PersonMessage, ...]
    commands: tuple[str, ...]
    unread_rows: int


# A row is None when the line it came from is not a JSON object.
type Row = Mapping[str, object] | None


def claude_session(rows: Sequence[Row]) -> SessionFacts:
    return _facts(rows, _claude_entries(rows))


def codex_session(rows: Sequence[Row]) -> SessionFacts:
    reader = RolloutReader(MAIN_RECORD)
    entries = (
        entry
        for number, row in enumerate(rows)
        if row is not None
        for entry in reader.read({**row, "ordinal": number})
    )
    return _facts(rows, entries)


def _claude_entries(rows: Sequence[Row]) -> Iterator[AnyEntry]:
    state = ParseState()
    for number, row in enumerate(rows):
        if row is not None:
            state, entries = parse_row(state, row, line=number)
            yield from entries


def _facts(rows: Sequence[Row], entries: Iterable[AnyEntry]) -> SessionFacts:
    own = [entry for entry in entries if entry.record == MAIN_RECORD]
    return SessionFacts(
        project=next((cwd for row in rows if row is not None and (cwd := _cwd(row))), None),
        messages=tuple(_messages(own)),
        commands=tuple(
            command for entry in own if isinstance(entry, ToolCall) and (command := _command(entry))
        ),
        unread_rows=rows.count(None) + sum(isinstance(entry, Anomaly) for entry in own),
    )


# Claude Code writes the working directory on each row, Codex in the payload of its opening row.
def _cwd(row: Mapping[str, object]) -> str | None:
    payload = row.get("payload")
    cwd = row.get("cwd") or (payload.get("cwd") if is_object_dict(payload) else None)
    return cwd if isinstance(cwd, str) else None


def _messages(entries: Iterable[AnyEntry]) -> Iterator[PersonMessage]:
    interrupted, opening = False, True
    for entry in entries:
        if isinstance(entry, Interrupt):
            interrupted = True
        # An origin names a source that is not a person. A leading "<" is markup the CLI wrote:
        # a slash command, a reminder, a notification.
        if not isinstance(entry, HumanInput) or entry.origin or entry.text.startswith("<"):
            continue
        signal = _signal(entry.text, interrupted=interrupted, opening=opening)
        interrupted, opening = False, False
        text = entry.text.strip()
        if signal is not None and 0 < len(text) <= MAX_MESSAGE_CHARS:
            yield PersonMessage(text, signal)


def _signal(text: str, *, interrupted: bool, opening: bool) -> Signal | None:
    if interrupted:
        return Signal.AFTER_INTERRUPT
    if _PREFERENCE_WORDING.search(text):
        return Signal.PREFERENCE_WORDING
    return None if opening else Signal.FOLLOW_UP


def _command(call: ToolCall) -> str | None:
    command = call.tool_input.get("command")
    if call.name not in _SHELL_TOOLS or not isinstance(command, str):
        return None
    command = _without_shell(command).strip()
    return command if len(command) <= MAX_COMMAND_CHARS and "\n" not in command else None


# Codex records `bash -lc '<command>'`; what is worth remembering is the command.
def _without_shell(command: str) -> str:
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    return argv[2] if len(argv) == 3 and argv[1] in ("-c", "-lc") else command


# The settings whose text says how the user works. Under any other name a text is reported as present
# and never shown: `env`, headers, server arguments and helper commands are where credentials live.
_SHOWN_SETTINGS = frozenset(
    {
        "approval_policy",
        "effortLevel",
        "language",
        "model",
        "model_provider",
        "model_reasoning_effort",
        "outputStyle",
        "permissions",
        "personality",
        "projects",
        "sandbox_mode",
    }
)


def setting_lines(settings: Mapping[str, object]) -> list[str]:
    """The structure of a settings file, one line per value."""
    return [
        line
        for key, value in settings.items()
        for line in _lines(key, value, key in _SHOWN_SETTINGS)
    ]


def _lines(path: str, value: object, shown: bool) -> list[str]:
    if is_object_dict(value):
        return [
            line for key, item in value.items() for line in _lines(f"{path}.{key}", item, shown)
        ]
    if is_object_list(value) and shown:
        return [line for item in value for line in _lines(f"{path}[]", item, shown)]
    if is_object_list(value):
        return [f"{path} (list of {len(value)}, not shown)"]
    if isinstance(value, bool) or (shown and isinstance(value, str)):
        return [f"{path}: {value}"]
    return [f"{path} ({type(value).__name__}, not shown)"]
