from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.api_contracts.live_chat import MAX_DRAFT_CHARS
from base.lm.harness import AssistantText, BridgeEvent, TextBlockCompleted, TextDelta

REPLY_DRAFT_INSTRUCTION = (
    f"For a final answer meant for the user, write {DISPLAY_TO_USER} on the first line "
    "of the answer text block, followed by a newline and the answer. "
    "Leave commentary, tool details, and internal reasoning unmarked."
)

_MAX_UNATTRIBUTED_BYTES = 64 << 10

type VisibleDraft = Callable[[int, int, str], None]


@dataclass(slots=True)
class _Block:
    number: int
    prefix: str | None = ""
    visible: bool = False
    index: int = 0
    closed: bool = False
    proven: bool = False
    pending: bytearray | None = None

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
    def __init__(self, harness: Harness, publish: VisibleDraft | None) -> None:
        self._required_evidence = {
            Harness.MEIVA: None,
            Harness.CLAUDE_CODE: None,
            Harness.CODEX: "codex_final_answer",
            Harness.ANTIGRAVITY: "agy_foreground_record",
        }[harness]
        self._blocks: dict[tuple[str, str], _Block] = {}
        self._publish = publish

    def proves_reply(self, event: BridgeEvent) -> bool:
        if not isinstance(event, (AssistantText, TextBlockCompleted)) or event.block is None:
            return False
        state = self._blocks.get((event.turn_id, event.block))
        return state is not None and state.proven and state.visible

    def observe(self, event: BridgeEvent, turn_id: str, *, admitted: bool) -> None:
        if not isinstance(event, (TextDelta, TextBlockCompleted)):
            return
        if event.turn_id != turn_id or not event.block or len(event.block) > 256:
            return
        key = (turn_id, event.block)
        block = self._blocks.get(key)
        if isinstance(event, TextBlockCompleted):
            if block is not None and event.kind == "reply":
                block.closed = True
                block.pending = None
            return
        if block is None and len(self._blocks) < 64:
            block = self._blocks[key] = _Block(len(self._blocks))
        if block is None or block.closed:
            return
        text = self._admit(block, event, admitted=admitted)
        if self._publish is not None:
            for offset in range(0, len(text), MAX_DRAFT_CHARS):
                self._publish(block.number, block.index, text[offset : offset + MAX_DRAFT_CHARS])
                block.index += 1

    def _admit(self, block: _Block, event: TextDelta, *, admitted: bool) -> str:
        if admitted and event.reply_evidence == self._required_evidence:
            block.proven = True
            prefix = "" if block.pending is None else block.pending.decode(errors="surrogatepass")
            block.pending = None
            return block.update(prefix + event.text)
        if (
            self._required_evidence == "agy_foreground_record"
            and event.reply_evidence is None
            and not block.proven
            and len(event.text) <= _MAX_UNATTRIBUTED_BYTES
        ):
            if block.pending is None:
                block.pending = bytearray()
            chunk = event.text.encode(errors="surrogatepass")
            if len(block.pending) + len(chunk) <= _MAX_UNATTRIBUTED_BYTES:
                block.pending.extend(chunk)
                return ""
        block.pending = None
        block.proven = False
        block.closed = True
        return ""
