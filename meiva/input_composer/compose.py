from collections.abc import Iterable
from datetime import datetime

from langchain_core.messages import HumanMessage

from base.agents.messages.envelope import inbound_head, inbound_tail
from base.agents.messages.inbound import InboundPeer
from base.agents.messages.kwargs import NoteTag
from base.agents.messages.reply_intent import REPLY_VISIBILITY_RULE
from base.agents.messages.timestamp_policy import TimestampPolicy

from .message import system_note_message

WORKSPACE_REPLY_INSTRUCTION = (
    "To share an existing workspace file in your Chat reply, use a Markdown link such as "
    "[Report](./report.md) or an image such as ![Plot](./plot.png). "
    "Use paths relative to your workspace. Never include its absolute host path."
)


def inbox_head(
    source: str,
    *,
    inputs: TimestampPolicy,
    created_at: datetime | None,
    peer: InboundPeer | None,
    attachment: str | None = None,
) -> str:
    head = inbound_head(source, inputs=inputs, created_at=created_at, peer=peer)
    if attachment is None:
        return head
    notice = (
        inbound_head("system:attachments", inputs=inputs, created_at=created_at)
        + attachment
        + inbound_tail("system:attachments")
    )
    return f"{notice}\n\n{head}"


def inbox_text(
    text: str,
    source: str,
    *,
    inputs: TimestampPolicy,
    created_at: datetime | None = None,
    peer: InboundPeer | None = None,
    attachment: str | None = None,
) -> tuple[str, int]:
    head = inbox_head(
        source, inputs=inputs, created_at=created_at, peer=peer, attachment=attachment
    )
    return head + text + inbound_tail(source), len(head)


def note(text: str, tag: NoteTag, *, now: datetime, inputs: TimestampPolicy) -> HumanMessage:
    return system_note_message(
        content=text, tag=tag, inputs=inputs, picked_up_at=now, created_at=now
    )


def turn_guidance(
    *, now: datetime, inputs: TimestampPolicy, include_visibility: bool
) -> HumanMessage:
    visibility = f"{REPLY_VISIBILITY_RULE}\n" if include_visibility else ""
    return system_note_message(
        content=(
            "MMH delivers free human chat and system notes in the user role. Each note's first "
            "line identifies its purpose and sender.\n"
            f"{visibility}{WORKSPACE_REPLY_INSTRUCTION}"
        ),
        heading="Notice from MMH (turn guidance)",
        tag=NoteTag.CONTEXT,
        picked_up_at=now,
        created_at=now,
        inputs=inputs,
    )


def text_input(notes: Iterable[HumanMessage], inbound: str) -> str:
    items: list[str] = [message.text for message in notes]
    if inbound:
        items.append(inbound)
    return "\n\n".join(items)
