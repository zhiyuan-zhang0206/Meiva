# meiva:note
# The `<system_note>` tags reserved strictly for Meiva Multi-Harness Runtime (MMHR) cross-agent and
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

import re

__all__ = [
    "CONTEXT_WINDOW_KEY_PREFIX",
    "SYSTEM_NOTE_CLOSE",
    "SYSTEM_NOTE_LEAD",
    "SYSTEM_NOTE_OPEN",
    "SYSTEM_NOTE_TRAIL",
    "context_window_key",
    "context_window_note",
    "has_standing_context",
    "is_context_window_key",
    "unwrap_system_note",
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


_STANDING_HEADING = "Standing context from Meiva Multi-Harness Runtime (MMHR):"
# meiva:note
# The first line of the note that opens a context window. It is how a session's own record tells that
# the window was given its standing context. A record is never rewritten, so a session that an earlier
# version opened keeps one of these older headings for good, with the name MMHR had then, and they
# stay readable.
_KNOWN_HEADING = re.compile(
    re.escape(_STANDING_HEADING)
    + r"|Standing context from Meiva Meta-Harness \(MMH\):"
    + r"|Notice from MMH \(context window \d{1,19}\)"
    + r"|(?:.* )?Notice from MMH \(turn guidance\):",
    re.ASCII,
)


def context_window_note(content: str) -> str:
    """The standing context of one context window."""
    return wrap_system_note(f"{_STANDING_HEADING}\n\n{content}")


# meiva:note
# The key is stored with the input it names, in session records that are never rewritten, so it keeps
# the abbreviation MMHR had when the first ones were written.
CONTEXT_WINDOW_KEY_PREFIX = "mmh-context-window:"


def context_window_key(root_key: str, revision: int) -> str:
    return f"{CONTEXT_WINDOW_KEY_PREFIX}{revision}:{root_key}"


def is_context_window_key(key: str, root_key: str) -> bool:
    """Whether MMHR made `key` to refresh the standing context of the turn `root_key` opened."""
    return key.startswith(CONTEXT_WINDOW_KEY_PREFIX) and key.endswith(f":{root_key}")


def has_standing_context(text: str) -> bool:
    """Recognize standing context in the leading notes of a recorded input."""
    while text.startswith(SYSTEM_NOTE_LEAD):
        body, end, text = text[len(SYSTEM_NOTE_LEAD) :].partition(SYSTEM_NOTE_TRAIL)
        if not end:
            break
        if _KNOWN_HEADING.fullmatch(body.partition("\n")[0]):
            return True
        text = text.lstrip()
    return False
