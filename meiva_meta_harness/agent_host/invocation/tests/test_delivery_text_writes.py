"""Streamed reasoning and hidden text reach viewers as deltas and agent.db once per block."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus, TimelineItemV4
from base.api_contracts.harness.arp.events import ArpEvent, TurnFaulted
from base.clock.tests.fakes import system_clock
from base.lm.harness import ReasoningDelta, TextBlockCompleted, TextDelta, ToolUse
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import (
    GapSession,
    OrderDriver,
    accept,
    delivery_writes,
    wait_for,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_TURN = "agy:gap-1"
_WORDS = [f"word{index} " for index in range(40)]
_THOUGHT = "".join(_WORDS)
_HIDDEN = f"MEIVA_HIDE_FROM_USER\n{_THOUGHT}"
_STREAMING, _COMPLETED = TimelineItemStatus.STREAMING, TimelineItemStatus.COMPLETED


class _StreamSession(GapSession):
    def __init__(self, harness: Harness) -> None:
        super().__init__()
        self.harness = harness.value

    async def close(self, *, reason: str = "closed") -> None:
        del reason
        self.push_eof()


class _Viewer:
    """What a connected page receives, and what a page opened afterwards reads."""

    def __init__(self, root: Path, harness: Harness) -> None:
        self.wake = asyncio.Event()
        self.writes = delivery_writes(root, self.wake)
        self.session = _StreamSession(harness)
        self.saved: dict[str, list[TimelineItemStatus]] = {}
        self.shown: dict[str, str] = {}
        self.delivery = DeliveryService(
            self.writes,
            system_clock(),
            OrderDriver(self.session),
            mint_selection=lambda: UUID(int=4001).hex,
            publish_item=self._upsert,
            publish_delta=self._delta,
        )

    def _upsert(self, _agent: UUID, item: TimelineItemV4) -> None:
        if item.kind in ("reasoning", "assistant_message"):
            self.saved.setdefault(item.kind.value, []).append(item.status)
            self.shown[item.kind.value] = item.payload
            self._open = (item.item_id, item.rev, item.kind.value)

    def _delta(self, _agent: UUID, item_id: str, rev: str, text: str) -> None:
        open_id, open_rev, kind = self._open
        assert (item_id, rev) == (open_id, open_rev)
        self.shown[kind] += text

    def stored(self) -> dict[str, tuple[TimelineItemStatus, str]]:
        path = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        with AGENT_DB.read(path, timeout_s=2) as conn:
            items = TimelineStoreV4().read_page(conn, limit=50).items
        return {item.kind.value: (item.status, item.payload) for item in items}

    async def send(self, *events: ArpEvent) -> None:
        for event in events:
            await self.session._events.put(event)

    @asynccontextmanager
    async def turn(self) -> AsyncGenerator[None]:
        _ = accept(self.writes, "go", InboxDelivery.STEER)
        stop = asyncio.Event()
        worker = asyncio.create_task(self.delivery.run_inbox(AGENT, self.wake, stop))
        try:
            await wait_for(lambda: bool(self.session.delivered_keys), "The turn did not start")
            await self.session.confirm_in_context(_TURN, self.session.delivered_keys)
            yield
        finally:
            stop.set()
            self.wake.set()
            await asyncio.wait_for(worker, 5)


def _thinking() -> list[ArpEvent]:
    return [ReasoningDelta(_TURN, word, block="thought") for word in _WORDS]


def _hidden() -> list[ArpEvent]:
    return [
        TextDelta(_TURN, text, block="note") for text in ("MEIVA_HIDE", "_FROM_USER\n", *_WORDS)
    ]


@pytest.mark.parametrize("harness", list(Harness))
async def test_a_streamed_block_is_saved_when_it_opens_and_when_it_closes(
    tmp_path: Path, harness: Harness
) -> None:
    viewer = _Viewer(tmp_path.resolve(), harness)
    async with viewer.turn():
        await viewer.send(*_thinking())
        await wait_for(lambda: viewer.shown.get("reasoning") == _THOUGHT, "Reasoning not shown")
        assert viewer.saved == {"reasoning": [_STREAMING]}
        await viewer.send(TextBlockCompleted(_TURN, "thought", "reasoning"), *_hidden())
        await wait_for(
            lambda: viewer.shown.get("assistant_message") == _HIDDEN, "Hidden text not shown"
        )
        assert viewer.saved["assistant_message"] == [_STREAMING]
        await viewer.send(TextBlockCompleted(_TURN, "note", "reply"))
        await wait_for(lambda: len(viewer.saved["assistant_message"]) == 2, "Text not saved")
    assert viewer.saved == {
        "reasoning": [_STREAMING, _COMPLETED],
        "assistant_message": [_STREAMING, _COMPLETED],
    }
    assert viewer.stored()["reasoning"] == (_COMPLETED, _THOUGHT)
    assert viewer.stored()["assistant_message"] == (_COMPLETED, _HIDDEN)


def _fault(session: GapSession) -> None:
    session._events.put_nowait(TurnFaulted(turn_id=_TURN, error="interrupted"))


def _next_step(session: GapSession) -> None:
    session._events.put_nowait(ToolUse(_TURN, "call", "Bash", {"command": "ls"}))


@pytest.mark.parametrize("end", [_fault, GapSession.push_eof, _next_step])
async def test_text_whose_block_never_closed_is_saved_as_received(
    tmp_path: Path, end: Callable[[GapSession], None]
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        await viewer.send(*_hidden())
        await wait_for(
            lambda: viewer.shown.get("assistant_message") == _HIDDEN, "Hidden text not shown"
        )
        assert viewer.stored()["assistant_message"][0] is _STREAMING
        end(viewer.session)
        await wait_for(
            lambda: viewer.stored()["assistant_message"] == (_COMPLETED, _HIDDEN),
            "The unfinished text was not saved",
        )


@pytest.mark.parametrize("end", [_fault, GapSession.push_eof])
async def test_a_call_without_a_result_is_closed_when_its_turn_ends(
    tmp_path: Path, end: Callable[[GapSession], None]
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        _next_step(viewer.session)
        await wait_for(lambda: "tool_call" in viewer.stored(), "The call was not saved")
        assert viewer.stored()["tool_call"][0] is _STREAMING
        end(viewer.session)
        await wait_for(
            lambda: viewer.stored()["tool_call"][0] is TimelineItemStatus.INTERRUPTED,
            "The call was left open",
        )
