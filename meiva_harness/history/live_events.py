"""Map live graph messages to ARP draft and work events, named as the record names them."""

from collections.abc import Callable, Sequence

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, ToolMessage

from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ReasoningDelta,
    TextBlockCompleted,
    TextDelta,
    TimelineItemAdded,
)
from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.host.boundary.json_values import is_object_dict
from meiva_harness.history.live_items import (
    BlockKind,
    block_key,
    call_key,
    new_notes,
    record_items,
)
from meiva_harness.lm.reasoning import to_canonical_reasoning


class MessageEvents:
    """Text streams as deltas. A finished thought, call or output is sent as the record's own item.

    A compaction removes the messages a step was made from, so the record of the turn may never
    name that step: what is sent here is then what the timeline keeps."""

    def __init__(self, turn_id: str, send: Callable[[ArpEvent], None]) -> None:
        self._turn_id = turn_id
        self._send = send
        self._blocks: dict[str, dict[tuple[BlockKind, int | str], str]] = {}
        self._calls: dict[str, tuple[str, tuple[BaseMessage, ...]]] = {}
        self._context: tuple[BaseMessage, ...] = ()
        self._opened = False

    def observe_context(self, messages: Sequence[BaseMessage]) -> None:
        """Send the notes that `messages`, the next model call's input, adds to the turn."""
        for item in new_notes(messages, turn_opens=not self._opened):
            self._send(TimelineItemAdded(self._turn_id, item))
        self._context = tuple(messages[-1:])
        self._opened = True

    def observe(self, message_id: str, message: AIMessageChunk | AIMessage | ToolMessage) -> None:
        match message:
            case AIMessageChunk():
                self._chunk(message_id, message)
            case AIMessage():
                self._finish(message_id, message)
            case ToolMessage():
                self._output(message)

    def _chunk(self, message_id: str, message: AIMessageChunk) -> None:
        content = to_canonical_reasoning(message.content)
        if isinstance(content, str):
            self._delta(message_id, 0, "reply", content)
        else:
            for offset, raw in enumerate(content):
                if isinstance(raw, str):
                    self._delta(message_id, offset, "reply", raw)
                elif is_object_dict(raw):
                    self._content(message_id, offset, raw)
        reasoning = message.additional_kwargs.get("reasoning_content")
        if isinstance(reasoning, str):
            self._delta(message_id, 0, "reasoning", reasoning)

    def _content(self, message_id: str, offset: int, raw: dict[str, object]) -> None:
        index = raw.get("index")
        index = index if isinstance(index, int | str) else offset
        if raw.get("type") == "text" and isinstance(text := raw.get("text"), str):
            self._delta(message_id, index, "reply", text)
        elif raw.get("type") == "thinking" and isinstance(text := raw.get("thinking"), str):
            self._delta(message_id, index, "reasoning", text)

    def _delta(self, message_id: str, index: int | str, kind: BlockKind, text: str) -> None:
        if not text:
            return
        blocks = self._blocks.setdefault(message_id, {})
        block = blocks.get((kind, index))
        if block is None:
            ordinal = sum(known == kind for known, _ in blocks)
            block = blocks[kind, index] = block_key(message_id, kind, ordinal)
        delta = TextDelta if kind == "reply" else ReasoningDelta
        self._send(delta(self._turn_id, text, block=block))

    def _finish(self, message_id: str, message: AIMessage) -> None:
        source = (*self._context, message)
        items = {item.item_id: item for item in record_items(source)}
        blocks = self._blocks.pop(message_id, {}).items()
        for (kind, _), block in blocks:
            if (thought := items.get(work_item_id("reasoning", block))) is not None:
                self._send(TimelineItemAdded(self._turn_id, thought))
            self._send(TextBlockCompleted(self._turn_id, block, kind))
        for call in message.tool_calls:
            if call["id"] is None:
                continue
            key = call_key(message_id, call["id"])
            self._calls[call["id"]] = key, source
            written = items[work_item_id("tool_call", key)]
            self._send(TimelineItemAdded(self._turn_id, written))
            # The output row opens with its call, to show how long the tool runs. The Host places it
            # behind all calls of the message.
            running = TimelineItem(
                item_id=work_item_id("tool_call_output", key),
                kind="tool_call_output",
                payload="",
                created_at=written.ended_at,
                started_at=written.ended_at,
                activity_pending=True,
            )
            self._send(TimelineItemAdded(self._turn_id, running))

    def _output(self, message: ToolMessage) -> None:
        if message.tool_call_id not in self._calls:
            return
        key, source = self._calls.pop(message.tool_call_id)
        items = {item.item_id: item for item in record_items((*source, message))}
        for kind in ("tool_call", "tool_call_output"):
            self._send(TimelineItemAdded(self._turn_id, items[work_item_id(kind, key)]))
