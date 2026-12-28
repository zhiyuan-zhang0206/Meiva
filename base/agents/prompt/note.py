"""Render framework notes as plain input facts."""

from datetime import datetime

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import NoteTag
from base.lm.system_note import wrap_system_note


def render_note(
    *,
    content: str,
    inputs: TimestampPolicy,
    tag: NoteTag,
    picked_up_at: datetime,
    created_at: datetime | None = None,
    heading: str | None = None,
) -> OpeningNote:
    stamp = inputs.prefix(created_at or picked_up_at)
    if heading is None:
        topic = (
            "Reply visibility correction"
            if tag is NoteTag.REPLY_VISIBILITY
            else tag.value.replace("_", " ").capitalize()
        )
        heading = f"{topic} from MMHR {stamp}".rstrip()
    else:
        heading = f"{stamp}{heading}"
    return OpeningNote(
        text=wrap_system_note(f"{heading}:\n\n{content}"),
        tag=tag,
        picked_up_at=picked_up_at,
        created_at=created_at,
    )
