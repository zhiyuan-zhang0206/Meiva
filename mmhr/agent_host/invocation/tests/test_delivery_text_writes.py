"""Live viewers see steps and text before records commit the conversation."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineBodyState,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.arp.events import ArpEvent, TimelineItemAdded, TurnFaulted
from base.api_contracts.harness.values import TimelineItem, work_item_id
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness import (
    AssistantText,
    ReasoningDelta,
    ReasoningText,
    TextBlockCompleted,
    TextDelta,
    ToolResult,
    ToolUse,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    write_projection,
)
from mmhr.agent_host.invocation.tests.delivery_fixture import (
    GapSession,
    OrderDriver,
    accept,
    delivery_writes,
    wait_for,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4
from mmhr.domain.timeline.visibility import evaluate_assistant_visibility
from mmhr.storage.schemas.agent import AGENT_DB
from mmhr.storage.schemas.host import HOST_DB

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
        self.held: tuple[TimelineItemV4, ...] = ()
        self.received: dict[str, TimelineItemV4] = {}
        self.discarded = False
        self.delivery = DeliveryService(
            self.writes,
            system_clock(),
            OrderDriver(self.session),
            mint_selection=lambda: UUID(int=4001).hex,
            publish_item=self._upsert,
            publish_delta=self._delta,
        )

    def _upsert(self, _agent: UUID, item: TimelineItemV4) -> None:
        if item.body_state is TimelineBodyState.UNAVAILABLE:
            self.discarded = True
            self.received = {
                key: row for key, row in self.received.items() if row.turn_id != item.turn_id
            }
            return
        self.received[item.item_id] = item
        if item.kind in ("reasoning", "assistant_message"):
            self.saved.setdefault(item.kind.value, []).append(item.status)
            self.shown[item.kind.value] = item.payload
            self._open = (item.item_id, item.rev, item.kind.value)

    def _delta(self, _agent: UUID, item_id: str, rev: str, text: str) -> None:
        open_id, open_rev, kind = self._open
        assert (item_id, rev) == (open_id, open_rev)
        self.shown[kind] += text
        row = self.received[item_id]
        self.received[item_id] = row.model_copy(update={"payload": row.payload + text})

    def preview(self) -> list[TimelineItemV4]:
        return sorted(self.received.values(), key=lambda row: int(row.seq))

    def preview_text(self, *kinds: str) -> list[str]:
        return [item.payload for item in self.preview() if item.kind in kinds]

    def page(self) -> tuple[TimelineItemV4, ...]:
        path = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        with AGENT_DB.read(path, timeout_s=2) as conn:
            return tuple(TimelineStoreV4().read_page(conn, limit=50).items)

    def rows(self, *kinds: str) -> list[str]:
        return [item.payload for item in self.page() if item.kind in kinds]

    def pushed(self) -> list[TimelineItemV4]:
        """The rows an open page has after its stream sent what changed since `held`."""
        path = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        rows = {item.item_id: item for item in self.held}
        with AGENT_DB.read(path, timeout_s=2) as conn:
            after = max(int(item.rev) for item in self.held)
            changes = TimelineStoreV4().read_changes_since(conn, after)
        rows |= {item.item_id: item for item in changes.items}
        return sorted(rows.values(), key=lambda item: int(item.seq))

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


async def test_completed_blocks_remain_preview_until_the_record(tmp_path: Path) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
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
        await wait_for(lambda: len(viewer.saved["assistant_message"]) == 2, "Text not shown")
        assert not viewer.rows("reasoning", "assistant_message")
    assert viewer.saved == {
        "reasoning": [_STREAMING, _COMPLETED],
        "assistant_message": [_STREAMING, _COMPLETED],
    }
    assert viewer.discarded
    assert not viewer.rows("reasoning", "assistant_message")


def _fault(session: GapSession) -> None:
    session._events.put_nowait(TurnFaulted(turn_id=_TURN, error="interrupted"))


def _next_step(session: GapSession) -> None:
    session._events.put_nowait(ToolUse(_TURN, "call", "Bash", {"command": "ls"}))


@pytest.mark.parametrize("end", [_fault, GapSession.push_eof, _next_step])
async def test_text_whose_block_never_closed_stays_transient(
    tmp_path: Path, end: Callable[[GapSession], None]
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        await viewer.send(*_hidden())
        await wait_for(
            lambda: viewer.shown.get("assistant_message") == _HIDDEN, "Hidden text not shown"
        )
        end(viewer.session)
        await wait_for(
            lambda: (
                viewer.discarded
                or viewer.saved.get("assistant_message") == [_STREAMING, _COMPLETED]
            ),
            "The unfinished preview was not closed",
        )
        assert not viewer.rows("assistant_message")


@pytest.mark.parametrize("end", [_fault, GapSession.push_eof])
async def test_a_run_without_a_result_is_closed_when_its_turn_ends(
    tmp_path: Path, end: Callable[[GapSession], None]
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        _next_step(viewer.session)
        await wait_for(
            lambda: bool(viewer.preview_text("tool_call_output")), "The run was not shown"
        )
        [output] = [row for row in viewer.preview() if row.kind == "tool_call_output"]
        assert output.status is _STREAMING
        end(viewer.session)
        await wait_for(lambda: viewer.discarded, "The preview was left open")
        assert not viewer.rows("tool_call", "tool_call_output")


_AT = datetime(2026, 12, 23, tzinfo=UTC)


def _thought(block: str, text: str) -> TimelineItem:
    return TimelineItem(item_id=work_item_id("reasoning", block), kind="reasoning", payload=text)


def _said(block: str, text: str) -> TimelineItem:
    kind = "assistant_message"
    return TimelineItem(item_id=work_item_id(kind, block), kind=kind, payload=text)


def _project(viewer: _Viewer, turn: str, *steps: TimelineItem, reply: str) -> None:
    """Write the final rows of `turn`, whose record holds `steps` and a reply in block `answer`."""
    at = _AT.isoformat()
    observation = TurnObservation(
        ProjectedTurnResult(
            harness="meiva", session_id="42", provider_turn_id=turn, checkpoint_id=f"end-{turn}"
        ),
        ProjectedTurnStatus.COMPLETED,
        (),
        started_at=at,
        ended_at=at,
        origin="harness",
    )
    with viewer.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            observation,
            TurnEvidencePlan(
                (*steps, _said("answer", reply)),
                has_reply=True,
                reply_mode="prefix" if reply.startswith("MEIVA_") else "naive",
                reply_text=reply,
            ),
            now=_AT,
        )


async def test_a_reply_keeps_its_record_time_after_a_preview(tmp_path: Path) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        await viewer.send(TextDelta(_TURN, "MEIVA_DISPLAY_TO_USER\nfinal", block="answer"))
        await wait_for(
            lambda: viewer.shown.get("assistant_message") == "final", "The reply did not open"
        )
        [preview] = [row for row in viewer.preview() if row.kind == "assistant_message"]
        assert preview.started_at is not None and preview.status is _STREAMING
        await viewer.send(
            TextDelta(_TURN, " reply", block="answer"),
            TextBlockCompleted(_TURN, "answer", "reply"),
        )
        await wait_for(
            lambda: viewer.saved["assistant_message"][-1] is _COMPLETED, "The text did not close"
        )
        assert not viewer.rows("assistant_message")
        _project(viewer, "one", reply="MEIVA_DISPLAY_TO_USER\nfinal reply")
        (row,) = (item for item in viewer.page() if item.kind == "assistant_message")
        assert (row.created_at, row.started_at) == (_AT.isoformat(), None)


async def test_a_step_shown_live_after_its_final_row_adds_no_second_row(tmp_path: Path) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        # A fast turn can be in the record before the host has read its events.
        _project(viewer, "fast", _thought("thought", "final thought"), reply="final reply")
        await viewer.send(
            *_thinking(),
            TextBlockCompleted(_TURN, "thought", "reasoning"),
            TextDelta(_TURN, "MEIVA_DISPLAY_TO_USER\nfinal reply", block="answer"),
            TextBlockCompleted(_TURN, "answer", "reply"),
            ToolUse(_TURN, "call", "Bash", {"command": "ls"}),
        )
        await wait_for(lambda: bool(viewer.preview_text("tool_call")), "The events were not read")
        assert viewer.rows("reasoning", "assistant_message") == ["final thought", "final reply"]


async def test_a_later_turn_that_reuses_a_step_id_keeps_both_rows(tmp_path: Path) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.MEIVA)
    async with viewer.turn():
        _project(viewer, "one", _thought("thought", "first thought"), reply="first")
        _project(viewer, "two", _thought("thought", "second thought"), reply="second")
        assert viewer.rows("reasoning", "assistant_message") == [
            "first thought",
            "first",
            "second thought",
            "second",
        ]


type _ToolKind = Literal["tool_call", "tool_call_output"]
_TOOL_KINDS: tuple[_ToolKind, ...] = ("tool_call", "tool_call_output")


def _use(name: str, message: str | None = None) -> ToolUse:
    block = None if message is None else f"{message}:{name}"
    return ToolUse(_TURN, name, "Bash", {"command": name}, block=block)


def _done(name: str) -> ToolResult:
    return ToolResult(_TURN, name, is_error=False, content=f"{name} done")


def _sent(kind: _ToolKind, name: str, *, pending: bool = False) -> TimelineItemAdded:
    """A step as Meiva Harness sends it: finished items under the names of its record."""
    at = system_clock().now().isoformat()
    item = TimelineItem(
        item_id=work_item_id(kind, name),
        kind=kind,
        payload=name if kind == "tool_call" else "" if pending else f"{name} done",
        started_at=at,
        ended_at=None if pending else at,
        activity_pending=True if pending else None,
    )
    return TimelineItemAdded(_TURN, item)


def _written(*names: str) -> list[ArpEvent]:
    return [
        event
        for name in names
        for event in (_sent("tool_call", name), _sent("tool_call_output", name, pending=True))
    ]


# Two model messages, of three calls and of two. Each harness reports them in its own way.
_ROUNDS: dict[str, list[ArpEvent]] = {
    # A call runs, and can end, while the next one of its message is still written.
    "claude": [
        *(_use("a1", "m1"), _done("a1"), _use("a2", "m1"), _use("a3", "m1")),
        *(_done("a3"), _done("a2")),
        *(_use("b1", "m2"), _done("b1"), _use("b2", "m2"), _done("b2")),
    ],
    # No message is named, but the calls run at the same time.
    "codex": [
        *(_use("a1"), _use("a2"), _use("a3"), _done("a2"), _done("a1"), _done("a3")),
        *(_use("b1"), _use("b2"), _done("b1"), _done("b2")),
    ],
    "meiva": [
        *_written("a1", "a2", "a3"),
        *(_sent("tool_call_output", name) for name in ("a1", "a2", "a3")),
        *_written("b1", "b2"),
        *(_sent("tool_call_output", name) for name in ("b1", "b2")),
    ],
}


_CALLS = (("a1", "a2", "a3"), ("b1", "b2"))
_EXPECTED = [text for calls in _CALLS for text in (*calls, *(f"{name} done" for name in calls))]


def _rounds_record() -> list[TimelineItem]:
    """The two messages as a record holds them, without any time."""
    return [
        TimelineItem(
            item_id=work_item_id(kind, name),
            kind=kind,
            payload=name if kind == "tool_call" else f"{name} done",
        )
        for calls in _CALLS
        for kind in _TOOL_KINDS
        for name in calls
    ]


@pytest.mark.parametrize("harness", _ROUNDS)
async def test_outputs_stand_after_all_calls_of_their_message_live_and_in_the_final_rows(
    tmp_path: Path, harness: str
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.CLAUDE_CODE)

    async with viewer.turn():
        await viewer.send(*_ROUNDS[harness])
        await wait_for(
            lambda: "b2 done" in viewer.preview_text(*_TOOL_KINDS), "The calls were not shown"
        )
        assert viewer.preview_text(*_TOOL_KINDS) == _EXPECTED
        _assert_outputs_name_their_calls(viewer.preview())
        assert not viewer.rows(*_TOOL_KINDS)
        _project(viewer, "parallel", *_rounds_record(), reply="done")
        assert viewer.rows(*_TOOL_KINDS) == _EXPECTED
        _assert_outputs_name_their_calls(viewer.page())


async def test_outputs_stand_after_all_calls_of_their_message_when_only_the_record_shows_them(
    tmp_path: Path,
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.CLAUDE_CODE)
    async with viewer.turn():
        _project(viewer, "parallel", *_rounds_record(), reply="done")
        assert viewer.rows(*_TOOL_KINDS) == _EXPECTED
        _assert_outputs_name_their_calls(viewer.page())


def _assert_outputs_name_their_calls(rows: Sequence[TimelineItemV4]) -> None:
    calls = {item.item_id: item.payload for item in rows if item.kind == "tool_call"}
    outputs = [item for item in rows if item.kind == "tool_call_output"]
    assert len(outputs) == len(calls) == 5
    for output in outputs:
        assert output.payload == f"{calls[output.parent_item_id or '']} done"


async def test_a_running_output_makes_way_for_the_next_call_and_for_nothing_else(
    tmp_path: Path,
) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.CODEX)
    kinds = ("reasoning", "tool_call", "tool_call_output")
    async with viewer.turn():
        await viewer.send(_use("one"), _use("two"))
        await wait_for(lambda: len(viewer.preview_text(*kinds)) == 4, "The calls were not shown")
        assert viewer.preview_text(*kinds) == ["one", "two", "", ""]
        assert [item.status for item in viewer.preview() if item.kind == "tool_call_output"] == [
            _STREAMING,
            _STREAMING,
        ]
        await viewer.send(ReasoningText(_TURN, "hm", block="thought"), _use("three"))
        await wait_for(lambda: "three" in viewer.preview_text(*kinds), "The call was not shown")
        assert viewer.preview_text(*kinds)[:6] == ["one", "two", "", "", "hm", "three"]
        await viewer.send(_done("two"), _done("one"))
        await wait_for(
            lambda: "one done" in viewer.preview_text(*kinds), "The output was not shown"
        )
        assert viewer.preview_text(*kinds)[:4] == ["one", "two", "one done", "two done"]


_SHOWN = "MEIVA_DISPLAY_TO_USER\nI will look."
_ANSWER = "MEIVA_DISPLAY_TO_USER\nDone."
_FOLDED = {
    "missing": "No marker.",
    "invalid": "MEIVA_SHOW_TO_USER\nWrong marker.",
    "hidden": "MEIVA_HIDE_FROM_USER\nHidden.",
}
_EVIDENCE: dict[Harness, Literal["codex_reply"] | None] = {
    Harness.MEIVA: None,
    Harness.CLAUDE_CODE: None,
    Harness.CODEX: "codex_reply",
    Harness.ANTIGRAVITY: None,
}


def _message(harness: Harness, block: str, text: str) -> list[ArpEvent]:
    return [
        TextDelta(_TURN, text, block, _EVIDENCE[harness]),
        AssistantText(_TURN, text, block=block, already_streamed=True),
    ]


def _call(name: str) -> ToolUse:
    return ToolUse(_TURN, name, "Bash", {"command": name})


def _call_record(name: str) -> list[TimelineItem]:
    return [
        TimelineItem(item_id=work_item_id(kind, name), kind=kind, payload=name)
        for kind in ("tool_call", "tool_call_output")
    ]


@pytest.mark.parametrize("harness", [Harness.CLAUDE_CODE, Harness.CODEX])
async def test_every_message_stands_before_the_next_call_live_and_in_the_final_rows(
    tmp_path: Path, harness: Harness
) -> None:
    viewer = _Viewer(tmp_path.resolve(), harness)
    kinds = ("assistant_message", "tool_call")
    async with viewer.turn():
        await viewer.send(
            *_message(harness, "said", _SHOWN),
            *(event for note in _FOLDED.items() for event in _message(harness, *note)),
            _call("ls"),
        )
        await wait_for(
            lambda: bool(viewer.preview_text("tool_call_output")), "The call was not shown"
        )
        said = [_SHOWN, *_FOLDED.values()]
        assert viewer.preview_text(*kinds)[:-1] == said
        shown = [
            evaluate_assistant_visibility(item).user_facing
            for item in viewer.preview()
            if item.kind == "assistant_message"
        ]
        assert shown.count(True) == 1
        await viewer.send(*_message(harness, "answer", _ANSWER))
        await wait_for(
            lambda: viewer.preview_text(*kinds)[-1] == _ANSWER, "The answer was not shown"
        )
        assert not viewer.rows(*kinds)
        notes = [_said(*note) for note in _FOLDED.items()]
        _project(viewer, "said", _said("said", _SHOWN), *notes, *_call_record("ls"), reply=_ANSWER)
        assert viewer.rows(*kinds) == [*said, "ls", _ANSWER]


async def test_steps_that_had_no_live_row_take_their_place_in_the_record(tmp_path: Path) -> None:
    viewer = _Viewer(tmp_path.resolve(), Harness.CODEX)
    kinds = ("reasoning", "assistant_message", "tool_call", "user_message")
    async with viewer.turn():
        await viewer.send(_call("one"), _call("two"), *_message(Harness.CODEX, "answer", _ANSWER))
        await wait_for(lambda: _ANSWER in viewer.preview_text(*kinds), "The answer was not shown")
        _ = accept(viewer.writes, "next prompt", InboxDelivery.QUEUE)
        viewer.held = viewer.page()
        _project(
            viewer,
            "late",
            _said("said", _SHOWN),
            *_call_record("one"),
            _thought("thought", "hm"),
            *_call_record("two"),
            _thought("last", "so"),
            reply=_ANSWER,
        )
        assert [
            item.payload
            for item in viewer.page()
            if item.kind in kinds and item.status != "pending"
        ] == [
            _SHOWN,
            "one",
            "hm",
            "two",
            "so",
            _ANSWER,
        ]
        assert tuple(viewer.pushed()) == viewer.page()


_NUMBERED_SENDER = UUID("0190a000-0000-7000-8000-000000000405")
_UNNUMBERED_SENDER = UUID("0190a000-0000-7000-8000-000000000406")


async def test_a_peer_message_keeps_the_number_of_its_sender(tmp_path: Path) -> None:
    writes = delivery_writes(tmp_path, asyncio.Event())
    with HOST_DB.write(writes.node.host_db, darwin=False, timeout_s=2) as conn:
        _ = conn.execute(
            "INSERT INTO fleet_aliases (agent_uuid, alias) VALUES (?, 405)",
            (str(_NUMBERED_SENDER),),
        )

    stored: list[str | None] = []
    for sender in (_NUMBERED_SENDER, _UNNUMBERED_SENDER):
        receipt = writes.accept(
            InboundRequest(
                AGENT,
                OriginPrincipal(f"agent:{sender}"),
                OperationKey(f"from-{sender}"),
                InboxKind.PEER,
                "hello",
            )
        ).receipt
        database = writes.node.agent_state_dir / str(AGENT) / "agent.db"
        with AGENT_DB.read(database, timeout_s=2) as conn:
            item = TimelineStoreV4().get_item(conn, f"inbox:{receipt.inbox_id}")
        assert item is not None and item.meta is not None
        stored.append(item.meta.input_sender_alias)

    assert stored == ["405", None]
