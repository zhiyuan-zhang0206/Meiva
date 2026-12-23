# meiva:note
# The `<system_note>` tags reserved strictly for Meiva Meta-Harness (MMH) cross-agent and
# platform messages delivered into underlying harnesses (peer messages, structured replies,
# schedules, lifecycle notes, and platform context). The open and close tags are on their
# own lines. Harness-internal prompt envelopes (`<attachment>`, `<background-task-notification>`,
# `<context-summary>`, `<harness-reminder>`, `<harness-notice>`) live in `base/lm/prompt_tags.py`.
#
# Both halves are built here and nowhere else, so they cannot drift apart: `wrap_system_note`
# for a standalone note, and `SYSTEM_NOTE_LEAD` / `SYSTEM_NOTE_TRAIL` for a producer that has
# to bracket a body it measures (an inbound's `meiva_inbound_body_start` is the lead's length).
# `unwrap_system_note` is the reader's inverse.
#
# This leaf lives in the LLM layer because that is the layer both sides of the message stack
# already reach. The agent layer importing the LLM layer is the one legal direction; the reverse
# would be a cycle.
# meiva:link meiva_harness/agent/messages/docs/message-format.md
from __future__ import annotations

__all__ = [
    "CONTEXT_WINDOW_KEY_PREFIX",
    "SYSTEM_NOTE_CLOSE",
    "SYSTEM_NOTE_LEAD",
    "SYSTEM_NOTE_OPEN",
    "SYSTEM_NOTE_TRAIL",
    "context_window_key",
    "context_window_note",
    "has_standing_context",
    "unwrap_system_note",
    "window_note_key",
    "wrap_system_note",
]

SYSTEM_NOTE_OPEN = "<system_note>"
SYSTEM_NOTE_CLOSE = "</system_note>"
# meiva:note
# The tags with the newline that always separates them from a body, so a reader can cut a
# body out by offset without parsing the text.
# meiva:link meiva_harness/agent/messages/docs/message-format.md
SYSTEM_NOTE_LEAD = f"{SYSTEM_NOTE_OPEN}\n"
SYSTEM_NOTE_TRAIL = f"\n{SYSTEM_NOTE_CLOSE}"


def wrap_system_note(content: str) -> str:
    return f"{SYSTEM_NOTE_LEAD}{content}{SYSTEM_NOTE_TRAIL}"


def unwrap_system_note(text: str) -> str:
    # meiva:note
    # A message written before the note carried tags comes back unchanged, so a reader can
    # apply this unconditionally.
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    if not (text.startswith(SYSTEM_NOTE_LEAD) and text.endswith(SYSTEM_NOTE_TRAIL)):
        return text
    return text[len(SYSTEM_NOTE_LEAD) : -len(SYSTEM_NOTE_TRAIL)]


_WINDOW_HEADING = "Notice from MMH (context window "


def context_window_note(revision: int, content: str) -> str:
    return wrap_system_note(f"{_WINDOW_HEADING}{revision})\n\n{content}")


CONTEXT_WINDOW_KEY_PREFIX = "mmh-context-window:"


def context_window_key(root_key: str, revision: int) -> str:
    return f"{CONTEXT_WINDOW_KEY_PREFIX}{revision}:{root_key}"


def has_standing_context(text: str) -> bool:
    """Recognize standing context in the leading notes of a recorded input."""
    while text.startswith(SYSTEM_NOTE_LEAD):
        body, end, text = text[len(SYSTEM_NOTE_LEAD) :].partition(SYSTEM_NOTE_TRAIL)
        if not end:
            break
        heading = body.partition("\n")[0]
        if (
            heading.endswith("Notice from MMH (turn guidance):")
            or _window_revision(body) is not None
        ):
            return True
        text = text.lstrip()
    return False


def window_note_key(root_key: str, text: str) -> str | None:
    """Recover the expected steering key from a standalone context-window note."""
    if not (text.startswith(SYSTEM_NOTE_LEAD) and text.endswith(SYSTEM_NOTE_TRAIL)):
        return None
    revision = _window_revision(unwrap_system_note(text))
    return context_window_key(root_key, revision) if revision is not None else None


def _window_revision(body: str) -> int | None:
    heading = body.partition("\n")[0]
    if not heading.startswith(_WINDOW_HEADING) or not heading.endswith(")"):
        return None
    number = heading[len(_WINDOW_HEADING) : -1]
    if not (0 < len(number) <= 19 and number.isascii() and number.isdecimal()):
        return None
    return int(number)
