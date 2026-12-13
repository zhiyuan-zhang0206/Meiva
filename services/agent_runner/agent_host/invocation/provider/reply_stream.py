from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import MAX_DRAFT_CHARS
from base.lm.harness import BridgeEvent, TextBlockCompleted, TextDelta

REPLY_DRAFT_INSTRUCTION = (
    f"For a final answer meant for the user, write {DISPLAY_TO_USER} on the first line "
    "of the answer text block, followed by a newline and the answer. "
    "Leave commentary, tool details, and internal reasoning unmarked."
)

type VisibleDraft = Callable[[int, int, str], None]


@dataclass(slots=True)
class _Block:
    number: int
    prefix: str | None = ""
    visible: bool = False
    index: int = 0
    closed: bool = False

    def update(self, text: str) -> str:
        if self.prefix is None:
            return text if self.visible else ""
        pending = self.prefix + text
        header, separator, body = pending.lstrip().partition("\n")
        if separator:
            self.prefix = None
            self.visible = header.rstrip() == DISPLAY_TO_USER
            return body if self.visible else ""
        if len(pending) <= 1_024 and DISPLAY_TO_USER.startswith(header.rstrip()):
            self.prefix = pending
        else:
            self.prefix = None
        return ""


class ProviderReplyDrafts:
    def __init__(self, harness: Harness, publish: VisibleDraft) -> None:
        self._required_evidence = {
            Harness.CLAUDE_CODE: None,
            Harness.CODEX: "codex_final_answer",
            Harness.ANTIGRAVITY: "agy_foreground_record",
        }[harness]
        self._blocks: dict[str, _Block] = {}
        self._publish = publish

    def observe(self, event: BridgeEvent, turn_id: str, *, admitted: bool) -> None:
        if not isinstance(event, (TextDelta, TextBlockCompleted)):
            return
        if event.turn_id != turn_id or not event.block or len(event.block) > 256:
            return
        block = self._blocks.get(event.block)
        if isinstance(event, TextBlockCompleted):
            if block is not None:
                block.closed = True
            return
        if block is None and len(self._blocks) < 64:
            block = self._blocks[event.block] = _Block(len(self._blocks))
        if block is None or block.closed:
            return
        if not admitted or event.reply_evidence != self._required_evidence:
            block.closed = True
            return
        text = block.update(event.text)
        for offset in range(0, len(text), MAX_DRAFT_CHARS):
            self._publish(block.number, block.index, text[offset : offset + MAX_DRAFT_CHARS])
            block.index += 1
