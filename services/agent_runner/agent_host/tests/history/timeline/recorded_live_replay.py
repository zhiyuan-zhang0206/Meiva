from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from typing import Protocol

import base.lm.harness as lh
from services.agent_runner.agent_host.timeline.drafts import ExternalDrafts


class ReplayClock(Protocol):
    def now(self) -> datetime: ...
    def set(self, value: datetime, /) -> None: ...


_REPLY_FRAMES = (lh.AssistantText, lh.TextBlockCompleted, lh.TextDelta)


async def replay_before_terminal(
    observer: ExternalDrafts,
    events: Sequence[tuple[datetime, lh.BridgeEvent]],
    clock: ReplayClock,
    session: str,
    fill_record: Callable[[], None],
    reply_unpublished: Callable[[], bool],
    *,
    observe_reply: bool,
) -> None:
    for at, event in events:
        if isinstance(event, (lh.ToolResult, lh.TurnCompleted)):
            continue
        if not observe_reply and isinstance(event, _REPLY_FRAMES):
            continue
        clock.set(at)
        if observe_reply and event is events[-2][1]:
            fill_record()
        if await observer.observe(event, session):
            _ = await observer.flush_completed()
    if not observe_reply:
        await _replay_late_frames(observer, events, clock, session, fill_record, reply_unpublished)


async def _replay_late_frames(
    observer: ExternalDrafts,
    events: Sequence[tuple[datetime, lh.BridgeEvent]],
    clock: ReplayClock,
    session: str,
    fill_record: Callable[[], None],
    reply_unpublished: Callable[[], bool],
) -> None:
    fill_record()
    _ = await observer.flush_completed()
    assert reply_unpublished()
    for _, event in events:
        if isinstance(event, _REPLY_FRAMES):
            clock.set(clock.now() + timedelta(milliseconds=50))
            if await observer.observe(event, session):
                _ = await observer.flush_completed()
