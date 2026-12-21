from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from langchain_core.messages import HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.note import render_note
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import NoteTag
from base.lm.prompt_tags import HARNESS_NOTICE_TAG, HARNESS_REMINDER_TAG, XmlTag
from meiva_harness.messages.kwargs import MeivaMsgType


# meiva:note
# Add `meiva_picked_up_at`: the moment this injected message is put into the LLM context, which
# the caller at the injection point reads from its clock. Distinct from `meiva_created_at`, which
# for an inbound is its arrival time. AIMessage and tool output are produced inside the context,
# so their `meiva_created_at` already is the read time and they carry no `meiva_picked_up_at`.
def _stamp_picked_up(kwargs: dict[str, object], picked_up_at: datetime) -> dict[str, object]:
    kwargs["meiva_picked_up_at"] = picked_up_at.isoformat()
    return kwargs


def _stamp_created_at(kwargs: dict[str, object], created_at: datetime | None) -> dict[str, object]:
    """Add the ISO-8601 `meiva_created_at` when a creation time is supplied.
    Omitting it (created_at None) leaves the message without a creation time."""
    if created_at is not None:
        kwargs["meiva_created_at"] = created_at.isoformat()
    return kwargs


# meiva:note
# The two times an inbound message carries: when its row arrived (`meiva_created_at`, omitted
# when unknown) and when the claim puts it into the context (`meiva_picked_up_at`).
@dataclass(frozen=True)
class InboundTimes:
    arrived_at: datetime | None
    picked_up_at: datetime


def inbound_message(
    *,
    content: str | Sequence[Mapping[str, object]],
    source: str,
    inbound_id: int | None,
    body_start: int,
    times: InboundTimes,
    image_urls: list[str] | None = None,
) -> HumanMessage:
    # meiva:link meiva_harness/agent/messages/docs/message-format.md
    kwargs: dict[str, object] = {
        "meiva_msg_type": MeivaMsgType.INBOUND.value,
        "meiva_source": source,
        "meiva_inbound_body_start": body_start,
    }
    if inbound_id is not None:
        kwargs["meiva_inbound_id"] = inbound_id
    if image_urls:
        kwargs["meiva_image_urls"] = image_urls
    # langchain types content as str | list[str | dict]; our block list is a
    # subset it accepts at runtime (a leading text block + native image blocks).
    normalized_content: str | list[str | dict[str, object]] = (
        content if isinstance(content, str) else [dict(item) for item in content]
    )
    return HumanMessage(
        content=normalized_content,
        additional_kwargs=_stamp_created_at(
            _stamp_picked_up(kwargs, times.picked_up_at), times.arrived_at
        ),
    )


def system_note_message(
    *,
    content: str,
    inputs: TimestampPolicy,
    tag: NoteTag,
    picked_up_at: datetime,
    created_at: datetime | None = None,
    heading: str | None = None,
) -> HumanMessage:
    """A framework-injected, system-styled note added to the conversation.
    Covers one-time guidance notes (SDK-primitive hints, the agent-reply
    pointer, the compact reminder, memory recall) and process-lifecycle
    transitions (terminate / restart-complete / resurrect).
    The tag identifies the note unless the caller supplies a more specific
    heading, such as the path of a project instruction file.

    Distinguished from inbound_message by `meiva_msg_type='system_note'`; the
    timeline read side renders it as a system_marker keyed on `tag`. Carries no
    inbound id. `tag` is a NoteTag —
    pyright statically catches a wrong/typo'd value.

    additional_kwargs:
        meiva_msg_type: "system_note"
        meiva_note_tag: the NoteTag value (drives the timeline chip)
        meiva_created_at: ISO-8601 wall-clock the note was produced. Omitted when
            not supplied.
        meiva_picked_up_at: ISO-8601 wall-clock the note was put into the LLM
            context.
    """
    return opening_note_message(
        render_note(
            content=content,
            inputs=inputs,
            tag=tag,
            picked_up_at=picked_up_at,
            created_at=created_at,
            heading=heading,
        )
    )


def _harness_heading(
    tag: NoteTag,
    inputs: TimestampPolicy,
    when: datetime,
    heading: str | None,
) -> str:
    stamp = inputs.prefix(when)
    if heading is not None:
        return f"{stamp}{heading}"
    topic = (
        "Reply visibility correction"
        if tag is NoteTag.REPLY_VISIBILITY
        else tag.value.replace("_", " ").capitalize()
    )
    return f"{topic} {stamp}".rstrip()


def _wrap_harness_note(envelope: XmlTag, body: str, note: OpeningNote) -> HumanMessage:
    return opening_note_message(
        OpeningNote(
            text=envelope.wrap(body),
            tag=note.tag,
            picked_up_at=note.picked_up_at,
            created_at=note.created_at,
        )
    )


def harness_note_message(
    *,
    content: str,
    inputs: TimestampPolicy,
    tag: NoteTag,
    picked_up_at: datetime,
    created_at: datetime | None = None,
    heading: str | None = None,
) -> HumanMessage:
    """A Meiva Harness internal notice wrapped in `<harness-notice>`.

    Omits `from MMH` attribution while keeping `meiva_msg_type='system_note'` and
    `meiva_note_tag` unchanged for timeline compatibility.
    """
    head = _harness_heading(tag, inputs, created_at or picked_up_at, heading)
    meta = OpeningNote(text="", tag=tag, picked_up_at=picked_up_at, created_at=created_at)
    return _wrap_harness_note(HARNESS_NOTICE_TAG, f"{head}:\n\n{content}", meta)


def harness_reminder_message(
    *,
    content: str,
    inputs: TimestampPolicy,
    tag: NoteTag,
    picked_up_at: datetime,
    created_at: datetime | None = None,
    heading: str | None = None,
) -> HumanMessage:
    """A Meiva Harness internal reminder wrapped in `<harness-reminder>`.

    Omits `from MMH` attribution while keeping `meiva_msg_type='system_note'` and
    `meiva_note_tag` unchanged for timeline compatibility.
    """
    head = _harness_heading(tag, inputs, created_at or picked_up_at, heading)
    meta = OpeningNote(text="", tag=tag, picked_up_at=picked_up_at, created_at=created_at)
    return _wrap_harness_note(HARNESS_REMINDER_TAG, f"{head}:\n\n{content}", meta)


def opening_note_message(note: OpeningNote) -> HumanMessage:
    kwargs: dict[str, object] = {
        "meiva_msg_type": MeivaMsgType.SYSTEM_NOTE.value,
        "meiva_note_tag": note.tag.value,
    }
    return HumanMessage(
        content=note.text,
        additional_kwargs=_stamp_created_at(
            _stamp_picked_up(kwargs, note.picked_up_at), note.created_at
        ),
    )
