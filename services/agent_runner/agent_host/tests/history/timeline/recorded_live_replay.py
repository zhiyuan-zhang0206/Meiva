import json
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol, cast

from pydantic import TypeAdapter

import base.lm.harness as lh
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.lm.harness.antigravity.transcript.input_store import text_sha256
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


class SteppableClock:
    def __init__(self, initial: datetime) -> None:
        self._now = initial

    def set(self, at: datetime) -> None:
        self._now = at

    def now(self) -> datetime:
        return self._now

    def clock(self) -> Clock:
        return Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=self.now)


RECORDINGS = Path(__file__).resolve().parents[6] / "tests/fixtures/runtime_timeline/recorded"
RECORDED_HARNESSES = ("antigravity", "claude_code", "codex")
_BRIDGE_TYPES = {
    event.__name__: TypeAdapter(event)
    for event in (
        lh.TurnStarted,
        lh.InputInContext,
        lh.ReasoningDelta,
        lh.ReasoningText,
        lh.TextDelta,
        lh.TextBlockCompleted,
        lh.AssistantText,
        lh.ToolUse,
        lh.ToolResult,
        lh.TurnCompleted,
    )
}


def read_recording(harness: str) -> list[tuple[datetime, lh.BridgeEvent]]:
    events: list[tuple[datetime, lh.BridgeEvent]] = []
    generations: dict[str, int] = {}
    for line in (RECORDINGS / harness / "bridge.jsonl").read_text().splitlines():
        frame = json.loads(line)
        event = _BRIDGE_TYPES[frame["kind"]].validate_python(frame["event"])
        if isinstance(event, lh.TurnStarted):
            generations[event.turn_id] = event.generation
        if (
            harness == "antigravity"
            and isinstance(event, lh.AssistantText)
            and event.generation == 0
        ):
            event = replace(event, generation=generations[event.turn_id])
        events.append((datetime.fromisoformat(frame["observed_at"]), event))
    return events


def fill_record(path: Path, harness: str, input_key: str) -> None:
    record = (RECORDINGS / harness / "record.jsonl").read_bytes()
    if harness == "antigravity":
        # meiva:link base/lm/harness/docs/transcript-projection.md
        first, rest = record.split(b"\n", 1)
        opening = cast(dict[str, object], json.loads(first))
        content = opening["content"]
        assert isinstance(content, str)
        request = content.partition("</USER_REQUEST>")[0].removeprefix("<USER_REQUEST>")
        opening["content"] = (
            f"<USER_REQUEST>\n<!-- meiva-input:{text_sha256(input_key)} -->{request}</USER_REQUEST>"
        )
        stamped = json.dumps(opening, separators=(",", ":")).encode("utf-8")
        assert len(stamped) <= len(first)
        record = stamped.ljust(len(first)) + b"\n" + rest
    _ = path.write_bytes(record)
