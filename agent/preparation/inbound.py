from pathlib import Path

from langchain_core.messages import BaseMessage

from agent.db import ClaimedInbound
from agent.messages import NoteTag, system_note_message
from base.agents.context import MeivaContext
from base.agents.messages.envelope import sender_class
from base.agents.messages.inbound import InboundKind

from .chat_inbound import build_chat_inbound


# meiva:link agent/messages/docs/message-format.md
def prepare_chat_inbound(ctx: MeivaContext, item: ClaimedInbound) -> list[BaseMessage]:
    return [
        build_chat_inbound(
            item,
            picked_up_at=ctx.require_clock().now(),
            envelope_inputs=ctx.timestamp_policy(),
            expand_command=ctx.require_commands().expand,
            gateway=lambda: ctx.gateway,
        )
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
    return item.kind in (InboundKind.CHAT, InboundKind.RESURRECT) and (
        sender_class(item.source) == "user"
    )


# meiva:link base/lm/harness/docs/fork.md
def fork_marker_text(prefix: str, source: str, agent_id: int, workspace: Path | None) -> str:
    where = "" if workspace is None else f" Your working directory is now {workspace}."
    return (
        f"{prefix}You have been forked from {source}. "
        f"You are now a new, independent agent with id {agent_id} — the "
        f"conversation above is inherited from {source}, not your own "
        f"history. Identity, memory and skill notes in that history belong "
        f"to {source}; the notes below this marker are yours. "
        f"Continue as agent {agent_id}.{where}"
    )


def prepare_external_inbound(ctx: MeivaContext, item: ClaimedInbound) -> list[BaseMessage]:
    from agent.preparation.prompt.context_notes import fork_notes, fork_tail_skills_note
    from base.agents.messages.lifecycle_text import by_who
    from base.agents.messages.reply_intent import delivery_disabled_entries
    from base.host.boundary.json_values import is_object_list
    from base.paths import workspace_dir

    kind = InboundKind(item.kind)
    if kind not in (InboundKind.FORK, InboundKind.RESURRECT):
        return prepare_steered_inbound(ctx, item)
    now = ctx.require_clock().now()
    inputs = ctx.timestamp_policy()
    if kind is InboundKind.RESURRECT:
        return [
            system_note_message(
                content=f"You have been resurrected by {by_who(item.source)}",
                tag=NoteTag.LIFECYCLE_RESURRECT,
                picked_up_at=now,
                created_at=now,
                inputs=inputs,
            )
        ]
    home = ctx.require_meiva_home()
    notes: list[BaseMessage] = [
        system_note_message(
            content=fork_marker_text(
                "", item.source, item.agent_id, workspace_dir(item.agent_id, home=home)
            ),
            tag=NoteTag.LIFECYCLE_FORK,
            picked_up_at=now,
            created_at=now,
            inputs=inputs,
        ),
        *fork_notes(ctx.plugin_registry(), ctx),
    ]
    tail_skills = (item.payload or {}).get("tail_skills")
    if is_object_list(tail_skills):
        prompt = ctx.require_agent().prompt
        note = fork_tail_skills_note(
            [skill for skill in tail_skills if isinstance(skill, str)],
            (*prompt.sdk_disable, *delivery_disabled_entries(prompt.user_delivery_mode)),
            home=home,
            environ=ctx.require_environ(),
            created_at=now,
            inputs=inputs,
        )
        if note is not None:
            notes.append(note)
    return notes
