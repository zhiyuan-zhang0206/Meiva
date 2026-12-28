# meiva:note
# The wording of the context notes, as functions of the values they state. Meiva Harness writes the
# execution timeout; MMHR writes the rest, and gives a bridged session the workspace files text too. Nothing in this module reads the process. The timezone note
# states the IANA name plus the offset in force at `now`, so a zone with daylight saving is correct on
# the day the window is established.
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from base.agents.to_user.models import DOCUMENT_FILENAME, LESSONS_FILENAME

_EXEC_TIMEOUT_FRAMING = (
    "Your execute_code call has a hard wall-clock timeout of "
    "{timeout_s:.0f} seconds ({timeout_display}). "
    "If your code exceeds this, it will be killed."
)

_TIMEZONE_FRAMING = (
    "Conversation timezone: {name} (UTC{offset}). Conversation timestamps "
    "without an offset use this timezone. Tool output, files and source "
    "messages may use other timezones; honor any explicit offset. When you "
    "record a time anywhere outside this conversation (a file, a memory note, "
    "a message to another machine), write ISO-8601 with an offset instead."
)

# An MCP client may cut the instructions of a server at 2048 characters, and a bridged session gets
# this text there, so it stays short.
_WORKSPACE_FILES = (
    "`{document}` in your workspace is the panel the user reads beside your messages. They may come "
    "back hours later and read only that. In the turn that changes it, bring it up to date: current "
    "result, decisions, open questions, next step. Delete what is outdated. Stay under {words} words "
    "and link details. An edit notifies nobody.\n\n"
    "`{lessons}` beside it is for your own mistakes, wrong assumptions and the user's corrections: "
    "what went wrong, and what to do differently. Read it before similar work. No progress reports, "
    "and nothing when there is no lesson; facts and rules belong in memory."
)


def _timeout_display(timeout_s: float) -> str:
    minutes = timeout_s / 60
    if minutes == int(minutes):
        n = int(minutes)
        return f"{n} minute" if n == 1 else f"{n} minutes"
    return f"{timeout_s:.0f} seconds"


def exec_timeout_text(timeout_s: float) -> str:
    return _EXEC_TIMEOUT_FRAMING.format(
        timeout_s=timeout_s, timeout_display=_timeout_display(timeout_s)
    )


def timezone_text(name: str, now: datetime) -> str:
    raw = now.strftime("%z")
    return _TIMEZONE_FRAMING.format(name=name, offset=f"{raw[:3]}:{raw[3:]}")


@dataclass(frozen=True)
class RuntimeSelection:
    harness: str
    model: str
    reasoning_effort: str | None = None


def agent_id_text(
    agent_id: UUID,
    *,
    alias: int | None,
    label: str | None,
    machine: str | None,
    workspace: str,
    runtime: RuntimeSelection | None = None,
) -> str:
    clauses: list[str] = []
    if alias is not None:
        clauses.append(f"alias: #{alias}")
    if label:
        clauses.append(f"label: {label}")
    if machine:
        clauses.append(f"machine: {machine}")
    if runtime is not None:
        clauses.append(f"harness: {runtime.harness}")
        selection = runtime.model + (
            f" (reasoning_effort: {runtime.reasoning_effort})" if runtime.reasoning_effort else ""
        )
        clauses.append(f"model: {selection}")
    detail = f" ({', '.join(clauses)})" if clauses else ""
    return (
        f"Your Agent ID is {agent_id}{detail}. Your workspace is {workspace}. It is yours alone and "
        "nothing cleans it up. Keep files you download or produce there, unless the work has a home "
        "of its own, such as a repository."
    )


def workspace_files_text(*, soft_limit_words: int) -> str:
    """How an Agent keeps the two files that are about its own work."""
    return _WORKSPACE_FILES.format(
        document=DOCUMENT_FILENAME, lessons=LESSONS_FILENAME, words=soft_limit_words
    )


def document_text(content: str | None, *, error: str | None) -> str:
    """What the user's panel shows now."""
    if error is not None:
        return f"`{DOCUMENT_FILENAME}` could not be read: {error}. Repair it."
    if content is None:
        return f"`{DOCUMENT_FILENAME}` is missing or empty, so the user sees no panel yet."
    return f"`{DOCUMENT_FILENAME}` now says:\n\n{content}"
