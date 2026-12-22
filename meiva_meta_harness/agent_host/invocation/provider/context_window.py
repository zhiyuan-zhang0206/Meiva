from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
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
    TurnCompleted,
    TurnStarted,
)
from base.lm.system_note import context_window_key

type WindowRenderer = Callable[[int], Awaitable[str]]
type ReadCompaction = Callable[[], Awaitable[int | None]]
type Steer = Callable[[SteerCommand], Awaitable[bool]]


class ContextUsageStore:
    """The last context reading each Agent's harness session reported."""

    def __init__(self) -> None:
        self._readings: dict[UUID, ContextUsage] = {}

    def record(self, agent: UUID, usage: ContextUsage) -> None:
        self._readings[agent] = usage

    def get(self, agent: UUID) -> ContextUsage | None:
        return self._readings.get(agent)

    def clear(self, agent: UUID) -> None:
        _ = self._readings.pop(agent, None)


@dataclass(frozen=True, slots=True)
class WindowRequest:
    render: WindowRenderer
    prefilled: bool


@dataclass(slots=True)
class ContextWindow:
    """Track live context delivery while the provider record can still be catching up."""

    resumed: bool = False
    revision: int = field(init=False, default=0)
    _delivered: int = field(init=False)
    _delivered_boundary: int | None = None
    _offered: dict[str, tuple[int, int | None]] = field(
        default_factory=dict[str, tuple[int, int | None]]
    )
    _active: tuple[str, WindowRenderer, ReadCompaction] | None = None
    _target: tuple[str, int] | None = None

    def __post_init__(self) -> None:
        self._delivered = 0 if self.resumed else -1

    @property
    def delivered(self) -> int:
        """The revision whose standing context the harness last accepted; -1 before the first."""
        return self._delivered

    @property
    def due(self) -> bool:
        """Whether the next input must carry the standing context."""
        return self.revision > self._delivered and not any(
            self.revision == offered for offered, _ in self._offered.values()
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

    async def prepare(
        self,
        entry: HarnessInput,
        request: WindowRequest,
        *,
        boundary: int | None,
        read_compaction: ReadCompaction,
    ) -> HarnessInput:
        self._active = (entry.key, request.render, read_compaction)
        revision = self.revision
        if not self.due:
            return entry
        if not request.prefilled or revision:
            text = await request.render(revision)
            entry = entry.with_lead_text(lambda rest: f"{text}\n\n{rest}" if rest else text)
        self._offered[entry.key] = (revision, boundary)
        return entry

    def withdraw(self, key: str) -> None:
        """Forget the offer of an input the harness never took."""
        _ = self._offered.pop(key, None)

    def compacted(self) -> None:
        self.revision += 1

    async def observe(self, event: ArpEvent, steer: Steer | None = None) -> None:
        if isinstance(event, ContextCompacted):
            self.compacted()
            if steer is not None and self._target is not None and self._target[0] == event.turn_id:
                await self._refresh(steer, self._target)
            return

        if isinstance(event, InputInContext):
            await self._accept(event.key)
        elif isinstance(event, (InputLost, InputRejected)):
            _ = self._offered.pop(event.key, None)

        self._observe_target(event)

    async def _accept(self, key: str) -> None:
        offer = self._offered.pop(key, None)
        if offer is None or offer[0] <= self._delivered:
            return
        revision, boundary = offer
        active = self._active
        if active is not None and key != active[0]:
            # A live steer can be accepted before its own note reaches the record.
            boundary = await active[2]()
        self._delivered = revision
        if boundary is not None:
            self._delivered_boundary = boundary

    def _observe_target(self, event: ArpEvent) -> None:
        if self._active is None:
            return
        key = self._active[0]
        if (isinstance(event, TurnStarted) and key in event.keys) or (
            isinstance(event, InputInContext) and key == event.key
        ):
            self._target = (event.turn_id, event.generation)
        elif (
            isinstance(event, TurnCompleted)
            and self._target is not None
            and self._target[0] == event.turn_id
        ):
            self._target = None

    async def _refresh(self, steer: Steer, target: tuple[str, int]) -> None:
        active = self._active
        if active is None:
            return
        root_key, render, _ = active
        revision = self.revision
        key = context_window_key(root_key, revision)
        entry = HarnessInput.of(key, await render(revision))
        if (
            self._active is active
            and self._target == target
            and await steer(SteerCommand(entry, *target))
        ):
            self._offered[key] = (revision, None)
