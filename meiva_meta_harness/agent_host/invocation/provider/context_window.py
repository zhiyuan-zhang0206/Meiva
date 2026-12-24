from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import Enum
from uuid import UUID

from base.api_contracts.harness.arp.commands import SteerCommand
from base.lm.harness import (
    ArpEvent,
    ContextCompacted,
    ContextUsage,
    HarnessInput,
    InputInContext,
    InputLost,
    InputRejected,
    ToolUse,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.lm.system_note import context_window_key

type WindowRenderer = Callable[[int], Awaitable[str]]
type ReadCompaction = Callable[[], Awaitable[int | None]]
type Steer = Callable[[SteerCommand], Awaitable[bool]]


class ContextUsageStore:
    """The last context reading each Agent's harness session reported."""

    def __init__(self, changed: Callable[[], None] = lambda: None) -> None:
        self._readings: dict[UUID, ContextUsage] = {}
        self._changed = changed

    def record(self, agent: UUID, usage: ContextUsage) -> None:
        if self._readings.get(agent) != usage:
            self._readings[agent] = usage
            self._changed()

    def get(self, agent: UUID) -> ContextUsage | None:
        return self._readings.get(agent)

    def clear(self, agent: UUID) -> None:
        if self._readings.pop(agent, None) is not None:
            self._changed()


# meiva:note
# When a running turn is given its standing context again after a compaction. Codex takes steered
# input before its next model call, so the compaction itself is the moment. Claude Code takes it only
# when a tool returns: sent any earlier, a turn that answers without another tool call leaves the note
# queued, the note then opens a turn of its own, and the Agent replies a second time. Whatever a turn
# did not take, the next input carries.
# meiva:link docs/decisions/agents/context/recall/2026-12-23-standing-context-inside-the-running-turn.md
class RefreshPoint(Enum):
    COMPACTION = "compaction"
    TOOL_CALL = "tool_call"
    NEXT_INPUT = "next_input"


@dataclass(frozen=True, slots=True)
class _Offer:
    revision: int
    boundary: int | None = None
    refresh: bool = False


# meiva:note
# The running turn, and the input its record is known by: the first one the turn took. A provider
# record recognizes a refresh note only by a key made from that input. A turn the harness began by
# itself has no such input until one joins it, and its record needs none.
@dataclass(frozen=True, slots=True)
class _Running:
    turn_id: str
    generation: int
    opening: str | None


@dataclass(slots=True)
class ContextWindow:
    """Track live context delivery while the provider record can still be catching up."""

    resumed: bool = False
    refresh_at: RefreshPoint = RefreshPoint.NEXT_INPUT
    revision: int = field(init=False, default=0)
    _delivered: int = field(init=False)
    _delivered_boundary: int | None = None
    _offered: dict[str, _Offer] = field(default_factory=dict[str, _Offer])
    _source: tuple[WindowRenderer, ReadCompaction] | None = None
    _running: _Running | None = None

    def __post_init__(self) -> None:
        self._delivered = 0 if self.resumed else -1

    @property
    def delivered(self) -> int:
        """The revision whose standing context the harness last accepted; -1 before the first."""
        return self._delivered

    @property
    def fresh(self) -> bool:
        """Whether the window is new and no input before this one has opened it."""
        return self._delivered < 0 and self.due

    @property
    def due(self) -> bool:
        """Whether the next input must carry the standing context."""
        return self.revision > self._delivered and not any(
            offer.revision == self.revision for offer in self._offered.values()
        )

    async def check(self, read_compaction: ReadCompaction) -> int | None:
        """Notice a compaction the live events did not report; return the record's boundary."""
        boundary = await read_compaction()
        if (
            boundary != self._delivered_boundary
            and boundary is not None
            and self.revision <= self._delivered
        ):
            self.compacted()
        return boundary

    async def offer(
        self,
        key: str,
        render: WindowRenderer,
        *,
        boundary: int | None,
        read_compaction: ReadCompaction,
    ) -> str | None:
        """The standing context the input `key` must carry, or None when the window has it."""
        self._source = (render, read_compaction)
        if not self.due:
            return None
        revision = self.revision
        text = await render(revision)
        self._offered[key] = _Offer(revision, boundary)
        return text

    def withdraw(self, key: str) -> None:
        """Forget the offer of an input the harness never took."""
        _ = self._offered.pop(key, None)

    def compacted(self) -> None:
        self.revision += 1

    async def observe(self, event: ArpEvent, steer: Steer) -> None:
        if isinstance(event, ContextCompacted):
            self.compacted()
        self._follow_turn(event)
        if isinstance(event, InputInContext):
            await self._accept(event.key)
        elif isinstance(event, (InputLost, InputRejected)):
            self.withdraw(event.key)
        if (running := self._refreshable(event)) is not None:
            await self._refresh(steer, running)

    def _refreshable(self, event: ArpEvent) -> _Running | None:
        """The running turn, when this event is a moment it can take its context again."""
        match self.refresh_at, event:
            case RefreshPoint.COMPACTION, ContextCompacted(turn_id=turn):
                pass
            case (
                RefreshPoint.COMPACTION | RefreshPoint.TOOL_CALL,
                ToolUse(turn_id=turn, parent_tool_use_id=None),
            ):
                pass
            case _:
                return None
        running = self._running
        return running if running is not None and running.turn_id == turn and self.due else None

    async def _accept(self, key: str) -> None:
        offer = self._offered.pop(key, None)
        if offer is None or offer.revision <= self._delivered:
            return
        boundary = offer.boundary
        if offer.refresh and self._source is not None:
            # A refresh can be accepted before its own note reaches the record.
            boundary = await self._source[1]()
        self._delivered = offer.revision
        if boundary is not None:
            self._delivered_boundary = boundary

    def _follow_turn(self, event: ArpEvent) -> None:
        running = self._running
        if isinstance(event, TurnStarted):
            opening = next((key for key in event.keys if not self._is_refresh(key)), None)
            self._running = _Running(event.turn_id, event.generation, opening)
        elif running is None:
            return
        elif isinstance(event, (TurnCompleted, TurnFaulted)):
            if event.turn_id == running.turn_id:
                self._running = None
        elif (
            isinstance(event, InputInContext)
            and running.opening is None
            and event.turn_id == running.turn_id
            and not self._is_refresh(event.key)
        ):
            self._running = replace(running, opening=event.key)

    def _is_refresh(self, key: str) -> bool:
        offer = self._offered.get(key)
        return offer is not None and offer.refresh

    async def _refresh(self, steer: Steer, running: _Running) -> None:
        if self._source is None:
            return
        revision = self.revision
        key = context_window_key(running.opening or running.turn_id, revision)
        # Registered first, so an input prepared meanwhile does not carry the same context.
        self._offered[key] = _Offer(revision, refresh=True)
        entry = HarnessInput.of(key, await self._source[0](revision))
        if not await steer(SteerCommand(entry, running.turn_id, running.generation)):
            self.withdraw(key)
