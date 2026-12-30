from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from base.agents.messages.reply_intent import (
    is_reply_marker_fragment,
    parse_reply_visibility,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.lm.harness import ArpEvent, AssistantText, TextBlockCompleted, TextDelta

type VisibleDraft = Callable[[str, str], Awaitable[None]]


@dataclass(slots=True)
class _Block:
    prefix: str | None = ""
    visible: bool = False
    closed: bool = False
    proven: bool = False

    def update(self, text: str) -> str:
        if self.prefix is None:
            return text if self.visible else ""
        pending = self.prefix + text
        parsed = parse_reply_visibility(pending)
        if parsed is not None and parsed[0]:
            body, self.visible = parsed
            self.prefix = None
            return body if self.visible else ""
        # Keep an incomplete marker/separator until the first body text makes the prefix
        # unambiguous. In particular, a CR may still be followed by an LF in the next delta.
        self.prefix = (
            pending
            if len(pending) <= 1_024 and (parsed is not None or is_reply_marker_fragment(pending))
            else None
        )
        return ""


class ProviderReplyDrafts:
    def __init__(self, harness: Harness, publish: VisibleDraft | None) -> None:
        self._required_evidence = {
            Harness.MEIVA: None,
            Harness.CLAUDE_CODE: None,
            Harness.CODEX: "codex_reply",
            Harness.ANTIGRAVITY: None,
        }[harness]
        self._blocks: dict[tuple[str, str], _Block] = {}
        self._publish = publish

    def proves_reply(self, event: ArpEvent) -> bool:
        if not isinstance(event, (AssistantText, TextBlockCompleted)) or event.block is None:
            return False
        state = self._blocks.get((event.turn_id, event.block))
        return state is not None and state.proven and state.visible

    async def observe(self, event: ArpEvent, turn_id: str, *, admitted: bool) -> None:
        if not isinstance(event, (TextDelta, TextBlockCompleted)):
            return
        if event.turn_id != turn_id or not event.block or len(event.block) > 256:
            return
        key = (turn_id, event.block)
        block = self._blocks.get(key)
        if isinstance(event, TextBlockCompleted):
            if block is not None and event.kind == "reply":
                block.closed = True
            return
        if block is None and len(self._blocks) < 64:
            block = self._blocks[key] = _Block()
        if block is None or block.closed:
            return
        text = self._admit(block, event, admitted=admitted)
        if text and self._publish is not None:
            await self._publish(event.block, text)

    def _admit(self, block: _Block, event: TextDelta, *, admitted: bool) -> str:
        if admitted and event.reply_evidence == self._required_evidence:
            block.proven = True
            return block.update(event.text)
        block.proven = False
        block.closed = True
        return ""
