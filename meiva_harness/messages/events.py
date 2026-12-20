"""Map live graph messages to disposable ARP draft and work events."""

from collections.abc import Callable
from typing import Literal

from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage

from base.api_contracts.harness.jsonl import (
    HarnessFrame,
    MessageBlockEndedFrame,
    MessageDeltaFrame,
    ToolEndedFrame,
    ToolStartedFrame,
)
from base.host.boundary.json_values import is_object_dict
from meiva_harness.lm.reasoning import to_canonical_reasoning

type BlockKind = Literal["reply", "reasoning"]


class MessageEvents:
    def __init__(self, turn_id: str, send: Callable[[HarnessFrame], None]) -> None:
        self._turn_id = turn_id
        self._send = send
        self._blocks: dict[str, dict[str, BlockKind]] = {}

    def observe(self, message_id: str, message: AIMessageChunk | AIMessage | ToolMessage) -> None:
        match message:
            case AIMessageChunk():
                self._chunk(message_id, message)
            case AIMessage():
                self._finish(message_id, message)
            case ToolMessage():
                self._send(
                    ToolEndedFrame(
                        version=2,
                        turn_id=self._turn_id,
                        tool_call_id=message.tool_call_id,
                        failed=message.status == "error",
                        text=message.text,
                    )
                )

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
        block = f"{message_id}:{kind}:{index}"
        self._blocks.setdefault(message_id, {})[block] = kind
        self._send(
            MessageDeltaFrame(version=2, turn_id=self._turn_id, block=block, kind=kind, text=text)
        )

    def _finish(self, message_id: str, message: AIMessage) -> None:
        for block, kind in self._blocks.pop(message_id, {}).items():
            self._send(
                MessageBlockEndedFrame(version=2, turn_id=self._turn_id, block=block, kind=kind)
            )
        for call in message.tool_calls:
            if call["id"] is not None:
                self._send(
                    ToolStartedFrame(
                        version=2,
                        turn_id=self._turn_id,
                        tool_call_id=call["id"],
                        name=call["name"],
                        arguments=call["args"],
                    )
                )
