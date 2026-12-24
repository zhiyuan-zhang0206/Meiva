from datetime import datetime

from base.agents.messages.envelope import inbound_head, inbound_tail
from base.agents.messages.inbound import InboundPeer
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.arp.jsonl import OpeningNote
from base.api_contracts.harness.values import NoteTag

from .note import render_note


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


def note(text: str, tag: NoteTag, *, now: datetime, inputs: TimestampPolicy) -> OpeningNote:
    return render_note(content=text, tag=tag, inputs=inputs, picked_up_at=now, created_at=now)
