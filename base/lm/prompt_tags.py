# meiva:note
# Semantic XML envelopes for non-human prompt blocks that are NOT MMH `<system_note>` platform
# messages: inline file attachments (`<attachment>`), background shell / watcher notifications
# (`<background-task-notification>`), Meiva Harness compaction summaries (`<context-summary>`),
# and harness-internal reminders and notices (`<harness-reminder>`, `<harness-notice>`).
#
# `<system_note>` in `base/lm/system_note.py` stays reserved strictly for Meiva Meta-Harness
# (MMH) cross-agent and platform messages delivered into underlying harnesses.
# meiva:link meiva_harness/agent/messages/docs/message-format.md
from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "ATTACHMENT_TAG",
    "BACKGROUND_TASK_TAG",
    "CONTEXT_SUMMARY_TAG",
    "HARNESS_NOTICE_TAG",
    "HARNESS_REMINDER_TAG",
    "HARNESS_XML_TAGS",
    "XmlTag",
    "unwrap_harness_tag",
]


@dataclass(frozen=True, slots=True)
class XmlTag:
    """An opening/closing XML tag pair placed on its own lines around a body."""

    name: str

    @property
    def open(self) -> str:
        return f"<{self.name}>"

    @property
    def close(self) -> str:
        return f"</{self.name}>"

    @property
    def lead(self) -> str:
        return f"{self.open}\n"

    @property
    def trail(self) -> str:
        return f"\n{self.close}"

    def wrap(self, content: str) -> str:
        return f"{self.lead}{content}{self.trail}"

    def unwrap(self, text: str) -> str | None:
        """Strip this outer envelope when it frames the entire text, else return None."""
        if text.startswith(self.lead) and text.endswith(self.trail):
            return text[len(self.lead) : -len(self.trail)]
        return None


ATTACHMENT_TAG = XmlTag("attachment")
BACKGROUND_TASK_TAG = XmlTag("background-task-notification")
CONTEXT_SUMMARY_TAG = XmlTag("context-summary")
HARNESS_REMINDER_TAG = XmlTag("harness-reminder")
HARNESS_NOTICE_TAG = XmlTag("harness-notice")

HARNESS_XML_TAGS: tuple[XmlTag, ...] = (
    ATTACHMENT_TAG,
    BACKGROUND_TASK_TAG,
    CONTEXT_SUMMARY_TAG,
    HARNESS_REMINDER_TAG,
    HARNESS_NOTICE_TAG,
)


def unwrap_harness_tag(text: str) -> str:
    """Remove one outer harness XML envelope if present, leaving inner literals untouched."""
    for tag in HARNESS_XML_TAGS:
        unwrapped = tag.unwrap(text)
        if unwrapped is not None:
            return unwrapped
    return text
