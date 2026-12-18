from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from base.lm.harness import (
    BridgeEvent,
    ContextCompacted,
    HarnessInput,
    InputInContext,
    InputLost,
    InputRejected,
    TurnCompleted,
    TurnStarted,
)
from base.lm.system_note import context_window_key

type WindowRenderer = Callable[[int], Awaitable[str]]
type Steer = Callable[[HarnessInput, str, int], Awaitable[bool]]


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
    _offered: dict[str, int] = field(default_factory=dict[str, int])
    _active: tuple[str, WindowRenderer] | None = None
    _target: tuple[str, int] | None = None

    def __post_init__(self) -> None:
        self._delivered = 0 if self.resumed else -1

    async def prepare(
        self,
        entry: HarnessInput,
        request: WindowRequest | None,
        *,
        compaction_due: bool | None = None,
    ) -> HarnessInput:
        if request is None:
            return entry
        if compaction_due and self.revision <= self._delivered:
            self.compacted()
        self._active = (entry.key, request.render)
        revision = self.revision
        if revision <= self._delivered or revision in self._offered.values():
            return entry
        if not request.prefilled or revision:
            text = await request.render(revision)
            entry = entry.with_lead_text(lambda rest: f"{text}\n\n{rest}" if rest else text)
        self._offered[entry.key] = revision
        return entry

    def finish(self) -> None:
        self._offered.clear()
        self._active = self._target = None

    def compacted(self) -> None:
        self.revision += 1

    async def observe(self, event: BridgeEvent, steer: Steer | None = None) -> None:
        if isinstance(event, ContextCompacted):
            self.compacted()
            if steer is not None and self._target is not None and self._target[0] == event.turn_id:
                await self._refresh(steer, self._target)
            return

        if isinstance(event, InputInContext):
            revision = self._offered.pop(event.key, -1)
            self._delivered = max(self._delivered, revision)
        elif isinstance(event, (InputLost, InputRejected)):
            _ = self._offered.pop(event.key, None)

        self._observe_target(event)

    def _observe_target(self, event: BridgeEvent) -> None:
        if self._active is None:
            return
        key, _ = self._active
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
        root_key, render = active
        revision = self.revision
        key = context_window_key(root_key, revision)
        entry = HarnessInput.of(key, await render(revision))
        if self._active is active and self._target == target and await steer(entry, *target):
            self._offered[key] = revision
