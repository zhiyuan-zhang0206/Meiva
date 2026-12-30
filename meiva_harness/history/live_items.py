"""Name and time a record's items as the live stream does.

A turn's items reach the host twice: as events while it runs and as record items when it is
committed. Both sides take the item id from here, so the record completes the rows the events
wrote instead of adding a second set.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Literal

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.harness.values import TimelineItem, work_item_id
from meiva_harness.history.meiva_harness_source import meiva_harness_message_identity
from meiva_harness.history.timeline import build_timeline_items
from meiva_harness.messages.kwargs import MeivaMsgType, message_read_time, read_meiva_kwargs

type BlockKind = Literal["reply", "reasoning"]


def block_key(message_id: str, kind: BlockKind, ordinal: int) -> str:
    """Name the `ordinal`-th block of `kind` that holds text. Providers number blocks differently
    in chunks and in the final message; the order within one kind is the same in both."""
    return f"{message_id}:{kind}:{ordinal}"


def call_key(message_id: str, call_id: str) -> str:
    """Name a tool call. Some providers count call ids from zero again in a later message."""
    return f"{message_id}:{call_id}"


def record_items(messages: Sequence[BaseMessage]) -> list[TimelineItem]:
    """Project a checkpoint's messages under the item ids and measured times of the live stream.

    An item whose message has no durable id keeps its position as its id."""
    # Build against the full checkpoint so the message and block coordinates stay stable.
    items, _ = build_timeline_items(
        messages, inputs=TimestampPolicy.off(), sealed_positions=range(len(messages))
    )
    seen: Counter[tuple[int, str]] = Counter()
    for item in items:
        position, block = _coordinates(item.item_id)
        message = messages[position]
        key = _live_key(messages, position, item.kind, seen[position, item.kind])
        seen[position, item.kind] += 1
        if item.kind == "reasoning":
            ended_at = read_meiva_kwargs(message).get("meiva_block_ended_at", {}).get(str(block))
            _set_span(item, ended_at)
        elif item.kind == "tool_call":
            _set_written_span(item, messages, position, block)
        elif item.kind == "tool_call_output":
            _set_span(item, item.created_at)
        if key is not None:
            item.item_id = work_item_id(item.kind, key)
    return items


def new_notes(messages: Sequence[BaseMessage], *, turn_opens: bool) -> list[TimelineItem]:
    """The notes the next model call reads for the first time.

    At the start of a later turn, what stands before the turn's input belongs to the turn before."""
    start = next(
        (i + 1 for i in reversed(range(len(messages))) if isinstance(messages[i], AIMessage)), 0
    )
    fresh = messages[start:]
    if turn_opens and start:
        first = next((i for i, message in enumerate(fresh) if _is_input(message)), len(fresh))
        fresh = fresh[first:]
    notes = [message for message in fresh if isinstance(message, HumanMessage)]
    return [
        item
        for item in record_items(notes)
        if item.kind == "system_note" and item.source_message_id is not None
    ]


def _is_input(message: BaseMessage) -> bool:
    return read_meiva_kwargs(message).get("meiva_msg_type") == MeivaMsgType.INBOUND


def _coordinates(item_id: str) -> tuple[int, int]:
    position, block = item_id.split(".")
    return int(position), int(block)


def _live_key(
    messages: Sequence[BaseMessage], position: int, kind: str, ordinal: int
) -> str | None:
    message = messages[position]
    message_id = meiva_harness_message_identity(message).message_id
    match message:
        case AIMessage() if message_id is not None:
            if kind == "tool_call":
                call_id = message.tool_calls[ordinal]["id"]
                return None if call_id is None else call_key(message_id, call_id)
            return block_key(message_id, "reasoning" if kind == "reasoning" else "reply", ordinal)
        case ToolMessage():
            caller = next(
                (m for m in reversed(messages[:position]) if isinstance(m, AIMessage)), None
            )
            caller_id = (
                None if caller is None else meiva_harness_message_identity(caller).message_id
            )
            return None if caller_id is None else call_key(caller_id, message.tool_call_id)
        case _:
            return message_id if kind in ("system_note", "user_message") else None


def _set_span(item: TimelineItem, ended_at: str | None) -> None:
    if ended_at is None or item.measured_duration_ms is None:
        return
    end = datetime.fromisoformat(ended_at)
    item.started_at = (end - timedelta(milliseconds=item.measured_duration_ms)).isoformat()
    item.ended_at = end.isoformat()


def _set_written_span(
    item: TimelineItem, messages: Sequence[BaseMessage], position: int, block: int
) -> None:
    """A tool call is written from the end of what came before it until it is complete.

    The time it runs belongs to its output."""
    ends = read_meiva_kwargs(messages[position]).get("meiva_block_ended_at", {})
    item.ended_at = ends.get(str(block), item.created_at)
    earlier = [end for index, end in ends.items() if int(index) < block]
    if earlier:
        item.started_at = max(earlier)
    elif position:
        item.started_at = message_read_time(messages[position - 1])
