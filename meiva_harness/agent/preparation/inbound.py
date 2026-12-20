from langchain_core.messages import BaseMessage

from base.agents.messages.envelope import sender_class
from base.agents.messages.inbound import ClaimedInbound, InboundKind
from meiva.support.context import MeivaContext
from meiva_harness.agent.messages import NoteTag, system_note_message
from meiva_harness.input_composer.chat_inbound import build_chat_inbound


# meiva:link meiva_harness/agent/messages/docs/message-format.md
def prepare_chat_inbound(ctx: MeivaContext, item: ClaimedInbound) -> list[BaseMessage]:
    prompt = ctx.meiva_harness_host_prompt
    notes = () if prompt is None else prompt.inbound_notes
    if item.source == "system:harness_switch" and notes:
        return list(notes)
    return [
        *notes,
        build_chat_inbound(
            item,
            picked_up_at=ctx.require_clock().now(),
            envelope_inputs=ctx.timestamp_policy(),
            expand_command=ctx.require_commands().expand,
        ),
    ]


def prepare_system_note_inbound(ctx: MeivaContext, item: ClaimedInbound) -> list[BaseMessage]:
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


def prepare_heartbeat_inbound(ctx: MeivaContext, item: ClaimedInbound) -> list[BaseMessage]:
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


def prepare_steered_inbound(ctx: MeivaContext, item: ClaimedInbound) -> list[BaseMessage]:
    kind = InboundKind(item.kind)
    match kind:
        case InboundKind.CHAT:
            return prepare_chat_inbound(ctx, item)
        case InboundKind.SYSTEM_NOTE:
            return prepare_system_note_inbound(ctx, item)
        case InboundKind.HEARTBEAT:
            return prepare_heartbeat_inbound(ctx, item)
        case _:
            raise ValueError(f"Inbound kind is not steerable: {item.kind!r} (id={item.id})")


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
