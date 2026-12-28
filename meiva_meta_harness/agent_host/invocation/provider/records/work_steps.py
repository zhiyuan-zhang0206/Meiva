from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime

from base.agents.messages.reply_intent import resolve_agent_reply
from base.api_contracts.harness.arp.events import TimelineItemAdded
from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.clock import utc_now
from base.lm.harness import (
    ArpEvent,
    AssistantText,
    ReasoningDelta,
    ReasoningText,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnStarted,
)
from base.lm.harness.session.transcript.call_order import message_of_block
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft
from base.lm.harness.session.transcript.entries import Order, ToolStatus
from base.lm.harness.session.transcript.record_file import scrub
from meiva_meta_harness.agent_host.history.transcript_timeline.items import (
    ReplyPolicy,
    format_tool_use,
    item_of,
)

_BODY_LIMIT = 32_768


def bounded_work_item(item: TimelineItem) -> TimelineItem:
    clean = scrub(item.payload)
    if not isinstance(clean, str):
        raise TypeError("Timeline work payload must be text")
    payload = clean if len(clean) <= _BODY_LIMIT else clean[:_BODY_LIMIT] + "\n[Truncated]"
    return item.model_copy(update={"payload": payload})


def work_chat_visibility(text: str) -> tuple[str, bool]:
    """What the timeline shows of a text, and whether it is for the user.

    A text without a valid marker is folded into Details. One that can still become a marker is
    empty."""
    return resolve_agent_reply(text, non_human_wake=False, explicit_visibility=True)


def appended_text(previous: TimelineItem | None, item: TimelineItem) -> str | None:
    """The text `item` adds to a row that is still open, or None when the row must be saved."""
    if (
        previous is None
        or not item.activity_pending
        or not item.payload.startswith(previous.payload)
        or item.model_copy(update={"payload": previous.payload}) != previous
    ):
        return None
    return item.payload[len(previous.payload) :]


@dataclass(slots=True)
class ProviderWorkSteps:
    publish: Callable[[TimelineItem], Awaitable[None]]
    clock: Callable[[], datetime] = field(default=utc_now)
    _started_at: dict[str, str] = field(default_factory=dict, init=False)
    _ended_at: dict[str, str] = field(default_factory=dict, init=False)
    _items: dict[str, TimelineItem] = field(default_factory=dict, init=False)
    _thinking_since: str | None = field(default=None, init=False)
    _turn_seen: bool = field(default=False, init=False)
    _texts: dict[tuple[DraftKind, str], str] = field(default_factory=dict, init=False)
    _tool_keys: dict[str, str] = field(default_factory=dict, init=False)
    # The model message of each call that names one, by item id.
    _messages: dict[str, str] = field(default_factory=dict, init=False)
    _proven: set[str] = field(default_factory=set, init=False)
    _confirmed: bool = field(default=False, init=False)
    _superseded: bool = field(default=False, init=False)

    def _reset_superseded(self) -> None:
        self._superseded = True
        self._items.clear()
        self._texts.clear()
        self._started_at.clear()
        self._ended_at.clear()
        self._thinking_since = None
        self._turn_seen = False

    def _note_turn_start(self, event: ArpEvent) -> None:
        if isinstance(event, TurnStarted) or not self._turn_seen:
            self._turn_seen = True
            if self._thinking_since is None:
                self._thinking_since = self.clock().astimezone(UTC).isoformat()

    async def _dispatch_event(
        self,
        event: ArpEvent,
        *,
        admitted: bool,
        input_key: str | None,
        input_keys: Collection[str] | None,
        reply_proven: bool,
    ) -> None:
        if isinstance(event, TimelineItemAdded):
            await self._keep(bounded_work_item(event.item))
        elif isinstance(event, (ToolUse, ToolResult)):
            await self._tool(event, input_key, input_keys)
        elif isinstance(event, (ReasoningDelta, ReasoningText, TextDelta, AssistantText)):
            await self._text(event, public_complete=admitted and reply_proven)
        elif isinstance(event, TextBlockCompleted):
            reasoning = event.kind == "reasoning"
            kind = DraftKind.REASONING if reasoning else DraftKind.ASSISTANT_MESSAGE
            _ = await self._settle(work_item_id(kind, event.block))
            if not reasoning and admitted and reply_proven:
                text = self._texts.get((DraftKind.ASSISTANT_MESSAGE, event.block), "")
                await self._chat(event.block, text, public_complete=True)

    async def observe(
        self,
        event: ArpEvent,
        origin: tuple[str, int],
        *,
        admitted: bool,
        current: bool = True,
        input_key: str | None = None,
        input_keys: Collection[str] | None = None,
        reply_proven: bool = False,
    ) -> None:
        if not self._matches_origin(event, origin, current=current, admitted=admitted):
            self._reset_superseded()
            return
        if admitted:
            await self._confirm()
        if getattr(event, "turn_id", None) != origin[0]:
            return
        self._note_turn_start(event)
        if isinstance(event, (ToolUse, ToolResult, TextDelta, AssistantText)) or (
            isinstance(event, TextBlockCompleted) and event.kind != "reasoning"
        ):
            await self._settle_open("reasoning")
        if isinstance(event, (ToolUse, ReasoningDelta, ReasoningText)):
            await self._settle_open("assistant_message")
        await self._dispatch_event(
            event,
            admitted=admitted,
            input_key=input_key,
            input_keys=input_keys,
            reply_proven=reply_proven,
        )

    def calls_beside(self, item_id: str) -> frozenset[str]:
        """The other calls of the model message that made this call, by item id."""
        message = self._messages.get(item_id)
        if message is None:
            return frozenset()
        return frozenset(
            call for call, named in self._messages.items() if named == message and call != item_id
        )

    async def finish(self) -> None:
        """Publish text whose block never closed, as far as it was received."""
        await self._settle_open("reasoning", "assistant_message")

    async def _settle_open(self, *kinds: str) -> None:
        for item_id, item in self._items.items():
            if item.kind in kinds and item.activity_pending:
                _ = await self._settle(item_id)

    async def _settle(self, item_id: str) -> bool:
        item = self._items.get(item_id)
        if item is None or not item.activity_pending:
            return False
        settled = item.model_copy(update={"activity_pending": None})
        self._thinking_since = now = self.clock().astimezone(UTC).isoformat()
        if item.kind != "assistant_message":
            self._ended_at[item_id] = now
            settled = settled.model_copy(update={"ended_at": now})
        self._items[item_id] = settled
        if self._confirmed or item_id in self._proven:
            await self.publish(settled)
        return True

    def _matches_origin(
        self, event: ArpEvent, origin: tuple[str, int], *, current: bool, admitted: bool
    ) -> bool:
        return (
            not self._superseded
            and current
            and (admitted or not self._confirmed)
            and (
                not isinstance(event, TurnStarted)
                or event.turn_id != origin[0]
                or event.generation == origin[1]
            )
        )

    async def _confirm(self) -> None:
        if self._confirmed:
            return
        self._confirmed = True
        for key, item in self._items.items():
            if key not in self._proven:
                await self.publish(item)

    async def _tool(
        self,
        event: ToolUse | ToolResult,
        input_key: str | None,
        input_keys: Collection[str] | None,
    ) -> None:
        if not event.tool_use_id or event.parent_tool_use_id is not None:
            return
        if isinstance(event, ToolUse):
            await self._open_tool(event, input_key, input_keys)
        elif (key := self._tool_keys.get(event.tool_use_id)) is not None:
            await self._finish_tool(event, key)

    @staticmethod
    def _accepts_input_key(
        record_input_key: str | None,
        input_key: str | None,
        input_keys: Collection[str] | None,
    ) -> bool:
        if record_input_key is None:
            return True
        if input_keys is not None:
            return record_input_key in input_keys or record_input_key == input_key
        return record_input_key == input_key

    async def _open_tool(
        self,
        event: ToolUse,
        input_key: str | None,
        input_keys: Collection[str] | None,
    ) -> None:
        if event.tool_use_id in self._tool_keys:
            return
        if not self._accepts_input_key(event.record_input_key, input_key, input_keys):
            return
        proven = event.record_input_key is not None and bool(event.block)
        key = (event.block if proven else None) or event.tool_use_id
        self._tool_keys[event.tool_use_id] = key
        if (message := message_of_block(event.block)) is not None:
            self._messages[work_item_id(DraftKind.TOOL_CALL, key)] = message
        await self._save(DraftKind.TOOL_CALL, key, "", tool=event, proven=proven)
        # The call is written now. Its run starts here, and so does what the model writes next.
        written_at = self._thinking_since
        await self._save(DraftKind.TOOL_CALL_OUTPUT, key, "", pending=True, proven=proven)
        self._thinking_since = written_at

    async def _finish_tool(self, event: ToolResult, key: str) -> None:
        output = work_item_id(DraftKind.TOOL_CALL_OUTPUT, key)
        running = self._items.get(output)
        if running is None or not running.activity_pending:
            return
        await self._save(
            DraftKind.TOOL_CALL_OUTPUT,
            key,
            f"Error\n{event.content}" if event.is_error else event.content,
            tool_status=ToolStatus.ERROR if event.is_error else ToolStatus.OK,
            proven=output in self._proven,
        )

    async def _text(
        self,
        event: ReasoningDelta | ReasoningText | TextDelta | AssistantText,
        *,
        public_complete: bool,
    ) -> None:
        reasoning = isinstance(event, (ReasoningDelta, ReasoningText))
        kind = DraftKind.REASONING if reasoning else DraftKind.ASSISTANT_MESSAGE
        block = event.block
        if not block:
            return  # Its row comes from the record, which names it.
        key = (kind, block)
        text = event.text
        if isinstance(event, (ReasoningDelta, TextDelta)):
            text = self._texts.get(key, "") + text
        elif event.already_streamed and key in self._texts:
            if not public_complete:
                _ = await self._settle(work_item_id(kind, block))
                return
            text = self._texts[key]
        text = text[: _BODY_LIMIT + 1]
        self._texts[key] = text
        if not reasoning:
            await self._chat(
                block,
                text,
                public_complete=public_complete and isinstance(event, AssistantText),
                pending=isinstance(event, TextDelta),
            )
        elif text.strip():
            await self._save(kind, block, text, pending=isinstance(event, ReasoningDelta))

    async def _chat(
        self, block: str, text: str, *, public_complete: bool, pending: bool = False
    ) -> None:
        body, visible = work_chat_visibility(text)
        if body.strip() and (public_complete or not visible):
            await self._save(DraftKind.ASSISTANT_MESSAGE, block, text, pending=pending)

    def _timing(self, kind: DraftKind, item_id: str, *, pending: bool) -> dict[str, object]:
        if kind == DraftKind.ASSISTANT_MESSAGE:
            previous = self._items.get(item_id)
            stamp = (
                self.clock().astimezone(UTC).isoformat()
                if previous is None
                else previous.created_at
            )
            # A settled row never reopens, so text arriving after that is saved as settled.
            open_text = pending and (previous is None or previous.activity_pending)
            return {"created_at": stamp, "activity_pending": True if open_text else None}
        now = self.clock().astimezone(UTC).isoformat()
        if item_id not in self._started_at:
            self._started_at[item_id] = self._thinking_since or now
            self._thinking_since = None
        if not pending and item_id not in self._ended_at:
            self._ended_at[item_id] = now
            self._thinking_since = now
        ended_at = self._ended_at.get(item_id)
        return {
            "started_at": self._started_at[item_id],
            "ended_at": ended_at,
            "activity_pending": True if pending and ended_at is None else None,
        }

    async def _save(
        self,
        kind: DraftKind,
        key: str,
        payload: str,
        *,
        tool: ToolUse | None = None,
        tool_status: ToolStatus | None = None,
        pending: bool = False,
        proven: bool = False,
    ) -> None:
        item_id = work_item_id(kind, key)
        draft = TimelineDraft(
            key=key,
            kind=kind,
            payload=payload,
            order=Order(0),
            record="",
            turn=None,
            tool_name=tool.name if tool else None,
            tool_input=tool.tool_input if tool else None,
            tool_status=tool_status,
        )
        item = bounded_work_item(
            item_of(
                draft,
                {},
                non_human=False,
                policy=ReplyPolicy(explicit_visibility=True, delivery_mode=None),
                render_tool=format_tool_use,
            ).model_copy(
                update={"item_id": item_id, **self._timing(kind, item_id, pending=pending)}
            )
        )
        await self._keep(item, proven=proven)

    async def _keep(self, item: TimelineItem, *, proven: bool = False) -> None:
        item_id = item.item_id
        self._items[item_id] = item
        if proven:
            self._proven.add(item_id)
        if self._confirmed or proven:
            await self.publish(item)
