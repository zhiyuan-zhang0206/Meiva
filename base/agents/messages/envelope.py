# meiva:note
# MMHR model-facing inbounds are user-role messages. This table describes their text framing:
#
# | Source or standalone tag     | Origin                              | Envelope    |
# |------------------------------|-------------------------------------|-------------|
# | user                         | Free human chat                     | Human chat  |
# | reply                        | Human question or report reply      | System note |
# | agent:<alias or UUID>         | Peer agent                          | System note |
# | external_agent:<subject>[:I] | Caller without a managed identity   | System note |
# | schedule:N                   | MMHR schedule                        | System note |
# | watcher:N                    | Watcher session                     | Background task notification |
# | shell:N                      | Background shell session            | Background task notification |
# | system / system:<subtype>     | MMHR lifecycle or context notice     | System note |
# | NoteTag.REPLY_VISIBILITY     | MMHR reply-visibility correction     | System note |
#
# The sender appears on the first line of a note. The optional timestamp goes on that same
# line; in human chat it occupies a line of its own. Readers cut the body out by offset.
# meiva:link meiva_harness/agent/messages/docs/message-format.md

from __future__ import annotations

import json
from datetime import datetime
from typing import Literal
from uuid import UUID

from base.agents.messages.inbound import InboundPeer
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.host.capabilities.agent.caller_identity import (
    CallerIdentity,
    is_caller_source,
)
from base.lm.prompt_tags import BACKGROUND_TASK_TAG
from base.lm.system_note import SYSTEM_NOTE_LEAD, SYSTEM_NOTE_TRAIL

__all__ = [
    "REPLY_SOURCE",
    "InboundSender",
    "inbound_body",
    "inbound_head",
    "inbound_tail",
    "sender_class",
    "validate_source",
    "wrap_inbound",
]

REPLY_SOURCE = "reply"
_AGENT_PREFIX = "agent:"
_SYSTEM_PREFIX = "system:"
_ID_SOURCE_LABELS = {
    "watcher": "Watcher notice from MMHR watcher",
    "shell": "Shell notice from MMHR shell session",
    "schedule": "Schedule fire from MMHR schedule",
}
_BACKGROUND_TASK_NAMESPACES = frozenset({"watcher", "shell"})


def _envelope_lead_trail(source: str) -> tuple[str, str]:
    if source == "user":
        return "", ""
    if source.partition(":")[0] in _BACKGROUND_TASK_NAMESPACES:
        return BACKGROUND_TASK_TAG.lead, BACKGROUND_TASK_TAG.trail
    return SYSTEM_NOTE_LEAD, SYSTEM_NOTE_TRAIL


def _check_id(value: str, source: str) -> None:
    if not (value.isascii() and value.isdecimal() and (value == "0" or not value.startswith("0"))):
        raise ValueError(f"source must carry <non-negative-int> id, got {source!r}")


def validate_source(source: str) -> None:
    """Validate the source namespace and identifier at the envelope boundary."""
    namespace, _, value = source.partition(":")
    if source in ("user", REPLY_SOURCE, "system"):
        return
    if namespace in _ID_SOURCE_LABELS:
        _check_id(value, source)
        return
    if is_caller_source(source):
        _ = CallerIdentity.from_source(source)
        return
    if namespace == "agent":
        if not (value.isascii() and value.isdecimal()):
            _ = UUID(value)
        return
    if (
        source.startswith(_SYSTEM_PREFIX)
        and value
        and value.isascii()
        and all(c.isalnum() or c in "_.-" for c in value)
    ):
        return
    raise ValueError(
        f"Unrecognized inbound source: {source!r} — "
        "must be 'system' / 'system:<subtype>' / 'agent:N' / 'external_agent:<subject>[:<instance>]' / "
        "'user' / 'reply' / 'watcher:N' / 'shell:N' / 'schedule:N'"
    )


InboundSender = Literal["user", "agent", "automation", "system"]


def sender_class(source: str | None) -> InboundSender:
    if source in ("user", REPLY_SOURCE):
        return "user"
    if source is None:
        return "system"
    if source.startswith(_AGENT_PREFIX) or is_caller_source(source):
        return "agent"
    if source.partition(":")[0] in _ID_SOURCE_LABELS:
        return "automation"
    return "system"


def _peer_identity(sender: str, alias: int | None, label: str | None) -> str:
    if sender.isdecimal():
        identity = f"#{sender}"
    else:
        identity = str(UUID(sender)) if alias is None else f"#{alias} ({UUID(sender)})"
    name = json.dumps(" ".join(label.splitlines()), ensure_ascii=False) + " " if label else ""
    return name + identity


def _note_label(source: str, peer: InboundPeer) -> str:
    namespace, _, value = source.partition(":")
    if source == REPLY_SOURCE:
        return "Reply from the human"
    if namespace == "agent":
        identity = _peer_identity(value, peer.alias, peer.label)
        topic = "Peer message" if peer.schedule_id is None else f"Schedule #{peer.schedule_id} fire"
        return f"{topic} from agent {identity}"
    if is_caller_source(source):
        return "Peer message from an unidentified agent"
    if namespace in _ID_SOURCE_LABELS:
        return f"{_ID_SOURCE_LABELS[namespace]} #{value}"
    return f"Notice from MMHR ({value.replace('_', ' ')})" if value else "Notice from MMHR"


def inbound_head(
    source: str,
    *,
    inputs: TimestampPolicy,
    created_at: datetime | None = None,
    peer: InboundPeer | None = None,
) -> str:
    """Build the model-facing header. Its character length locates the body."""
    validate_source(source)
    stamp = inputs.prefix(created_at).rstrip()
    if source == "user":
        return f"{stamp}\n\n" if stamp else ""
    lead, _ = _envelope_lead_trail(source)
    label = _note_label(source, peer or InboundPeer())
    suffix = f" {stamp}" if stamp else ""
    return f"{lead}{label}{suffix}:\n\n"


def inbound_tail(source: str) -> str:
    _, trail = _envelope_lead_trail(source)
    return trail


def wrap_inbound(
    content: str,
    source: str,
    *,
    inputs: TimestampPolicy,
    created_at: datetime | None = None,
    peer: InboundPeer | None = None,
) -> str:
    head = inbound_head(
        source,
        inputs=inputs,
        created_at=created_at,
        peer=peer,
    )
    return head + content + inbound_tail(source)


def inbound_body(text: str, *, source: str, body_start: int) -> str:
    """Read the original body by offset and remove the envelope's closing line."""
    body = text[body_start:]
    lead, trail = _envelope_lead_trail(source)
    if lead and body_start >= len(lead) and text.startswith(lead):
        return body.removesuffix(trail)
    return body
