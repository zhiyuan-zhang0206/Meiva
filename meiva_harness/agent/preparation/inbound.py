from langchain_core.messages import BaseMessage

from base.agents.messages.envelope import sender_class
from base.agents.messages.inbound import ClaimedInbound, InboundKind
from base.api_contracts.harness.arp.jsonl import OpeningNote
from meiva_harness.agent.messages import NoteTag, system_note_message
from meiva_harness.context.turn.run import HarnessContext
from meiva_harness.input_composer.chat_inbound import build_chat_inbound
from meiva_harness.input_composer.message import opening_note_message


# meiva:link meiva_harness/agent/messages/docs/message-format.md
def prepare_chat_inbound(ctx: HarnessContext, item: ClaimedInbound) -> list[BaseMessage]:
    if not item.content.strip() and item.attachment_notice is None:
        # A harness switch: the handoff is the context that came with it.
        return []
    return [
        build_chat_inbound(
            item,
            picked_up_at=ctx.require_clock().now(),
            envelope_inputs=ctx.timestamp_policy(),
            expand_command=ctx.require_commands().expand,
        ),
    ]


def context_message(ctx: HarnessContext, item: ClaimedInbound) -> BaseMessage:
    """What MMHR says in front of an input, already rendered."""
    note = OpeningNote(
        text=item.content,
        tag=NoteTag.CONTEXT,
        picked_up_at=ctx.require_clock().now(),
        created_at=None,
    )
    return opening_note_message(note)


def prepare_system_note_inbound(ctx: HarnessContext, item: ClaimedInbound) -> list[BaseMessage]:
    now = ctx.require_clock().now()
    return [
        system_note_message(
            content=item.content,
            tag=system_note_tag(item.payload),
            picked_up_at=now,
            created_at=item.created_at,
            inputs=ctx.timestamp_policy(),
        )
    ]


def prepare_heartbeat_inbound(ctx: HarnessContext, item: ClaimedInbound) -> list[BaseMessage]:
    now = ctx.require_clock().now()
    return [
        system_note_message(
            content=item.content,
            tag=NoteTag.HEARTBEAT,
            picked_up_at=now,
            created_at=now,
            inputs=ctx.timestamp_policy(),
        )
    ]


def system_note_tag(payload: dict[str, object] | None) -> NoteTag:
    if not payload:
        raise ValueError("system_note inbound requires a payload with 'note_tag'")
    raw = payload.get("note_tag")
    if not isinstance(raw, str):
        raise TypeError(f"system_note inbound 'note_tag' must be a NoteTag value, got {raw!r}")
    try:
        return NoteTag(raw)
    except ValueError as exc:
        raise ValueError(f"system_note inbound 'note_tag' {raw!r} is not a NoteTag value") from exc


def is_human_wake_item(item: ClaimedInbound) -> bool:
    return item.kind == InboundKind.CHAT and sender_class(item.source) == "user"
