"""A timeline that cannot be written stops no turn, settlement or switch, and catches up later.

The faults are triggers inside `agent.db`, so SQLite itself refuses the write."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from sqlite3 import IntegrityError
from threading import Event
from typing import override
from uuid import UUID

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelineItemStatus, TimelineItemV4
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    ReasoningDelta,
    TextBlockCompleted,
    TextDelta,
    ToolUse,
    TurnFaulted,
)
from base.api_contracts.harness.arp.jsonl import CommittedTurn, TurnRef
from base.api_contracts.harness.values import work_item_id
from base.clock.tests.fakes import system_clock
from base.lm.harness.protocol import HarnessSession
from base.log import logger
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
from meiva_meta_harness.agent_host.invocation.host_local import HarnessTurn, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_session import (
    RecordDrain,
    Terminal,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.lane_records import LaneRecords
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.startup import record_observations
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.managed.stop_fixture import (
    killed_during_a_turn,
    killed_record,
    start_next_host,
    stop_notes,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.meiva_config_fixture import (
    meiva_config,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnStatus,
    ProviderTurn,
    observe_meiva_turn,
    projection_gap,
)
from meiva_meta_harness.agent_host.invocation.provider.record_analysis import RecordAnalysisBatch
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import RecordProfile
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    read_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_inbox,
)
from meiva_meta_harness.agent_host.invocation.settlement.settled_input import is_settled
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import (
    GapSession,
    OrderDriver,
    accept,
    delivery_writes,
    wait_for,
)
from meiva_meta_harness.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
    SESSION,
    QueuedLane,
    accept_batch,
    from_user,
    record_config,
    record_driver,
    record_host,
    record_path,
    record_time,
    recover,
    running_driver,
    said,
    write_turn,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

_TURN = "agy:gap-1"


def _refuse(writes: HostLocalWrites, condition: str, *, on: str = "INSERT") -> None:
    """Make SQLite refuse every timeline write that meets `condition`."""
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            f"CREATE TRIGGER refused_{on} BEFORE {on} ON timeline_items WHEN {condition} "
            "BEGIN SELECT RAISE(ABORT, 'the timeline is refused'); END"
        )


def _accept_writes(writes: HostLocalWrites, *, on: str = "INSERT") -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(f"DROP TRIGGER refused_{on}")


def _rows(writes: HostLocalWrites) -> tuple[TimelineItemV4, ...]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return TimelineStoreV4().read_page(conn, limit=100).items


def _not_shown(writes: HostLocalWrites) -> list[str]:
    """What the timeline says that it lacks."""
    return [row.item_id for row in _rows(writes) if row.source == "status:failed"]


def _revision(writes: HostLocalWrites) -> int:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return TimelineStoreV4().head_cursor(conn)[1]


def _not_shown_text(writes: HostLocalWrites) -> str:
    [note] = [row for row in _rows(writes) if row.source == "status:failed"]
    assert note.item_id.endswith(":not-shown")
    return note.payload


def _nobody_publishes() -> bool:
    return False


class _Lane:
    """A lane whose session reports what the test sends."""

    def __init__(self, root: Path, driver: type[OrderDriver] = OrderDriver) -> None:
        self.wake = asyncio.Event()
        self.writes = delivery_writes(root, self.wake)
        self.session = GapSession()
        self.session.harness = Harness.MEIVA.value
        self.published: list[str] = []
        self.service = DeliveryService(
            self.writes,
            system_clock(),
            driver(self.session),
            mint_selection=lambda: "selection",
            publish_item=lambda _agent, item: self.published.append(item.item_id),
            publish_delta=lambda _agent, _item, _rev, _text: None,
        )

    async def run(self, *events: ArpEvent, until: Callable[[], bool]) -> None:
        _ = accept(self.writes, "go", InboxDelivery.STEER)
        stop = asyncio.Event()
        worker = asyncio.create_task(self.service.run_inbox(AGENT, self.wake, stop))
        try:
            await wait_for(lambda: bool(self.session.delivered_keys), "The turn did not start")
            await self.session.confirm_in_context(_TURN, self.session.delivered_keys)
            for event in events:
                await self.session._events.put(event)
            await wait_for(until, "The events were not handled")
            assert not self.service._lane(AGENT).exited
        finally:
            stop.set()
            self.wake.set()
            await asyncio.wait_for(worker, 5)


def _kinds(writes: HostLocalWrites) -> set[str]:
    return {row.kind.value for row in _rows(writes)}


@pytest.mark.parametrize(
    "step",
    [
        (ReasoningDelta(_TURN, "a thought", block="thought"),),
        (
            TextDelta(_TURN, f"{DISPLAY_TO_USER}\nan answer", block="answer"),
            TextBlockCompleted(_TURN, "answer", "reply"),
        ),
    ],
    ids=["step", "streamed reply"],
)
async def test_a_live_step_that_cannot_be_saved_does_not_end_the_session(
    tmp_path: Path, step: tuple[ArpEvent, ...]
) -> None:
    lane = _Lane(tmp_path.resolve())
    _refuse(lane.writes, "NEW.kind IN ('reasoning', 'assistant_message')")
    await lane.run(
        *step,
        ToolUse(_TURN, "call", "Bash", {"command": "ls"}),
        until=lambda: "tool_call_output" in _kinds(lane.writes),
    )
    assert work_item_id("tool_call", "call") in lane.published


async def test_a_delivered_input_whose_row_cannot_change_does_not_end_the_session(
    tmp_path: Path,
) -> None:
    lane = _Lane(tmp_path.resolve())
    _refuse(lane.writes, "OLD.inbox_id IS NOT NULL", on="UPDATE")
    await lane.run(
        ToolUse(_TURN, "call", "Bash", {"command": "ls"}),
        until=lambda: "tool_call_output" in _kinds(lane.writes),
    )


async def test_a_live_row_names_the_turn_that_is_open(tmp_path: Path) -> None:
    """The rows of an older turn go before it, and the turn that runs has no other name yet."""
    lane = _Lane(tmp_path.resolve())
    named: set[tuple[str | None, str | None]] = set()

    def both_shown() -> bool:
        live = [row for row in _rows(lane.writes) if row.turn_id == "selection"]
        if {row.kind.value for row in live} < {"assistant_message", "tool_call"}:
            return False
        with lane.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            turn = read_open_turn(conn)
        assert turn is not None
        assert turn.session_id == "session"
        named.update((row.meta.session_id, row.meta.provider_turn_id) for row in live)
        return named == {(turn.session_id, turn.provider_turn_id)}

    await lane.run(
        TextDelta(_TURN, f"{DISPLAY_TO_USER}\nan answer", block="answer"),
        ToolUse(_TURN, "call", "Bash", {"command": "ls"}),
        until=both_shown,
    )


async def test_the_open_turn_is_recorded_when_no_step_can_be_saved(tmp_path: Path) -> None:
    lane = _Lane(tmp_path.resolve())
    _refuse(lane.writes, "NEW.kind <> 'user_message'")

    def active_at() -> str | None:
        with lane.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            turn = read_open_turn(conn)
        return None if turn is None else turn.active_at

    advanced = asyncio.Event()

    async def use_a_tool() -> None:
        await wait_for(lambda: bool(lane.service.running_inputs(AGENT)), "No input was read")
        await asyncio.sleep(0.1)  # The write that names the input is over.
        before = active_at()
        await lane.session._events.put(ToolUse(_TURN, "call", "Bash", {"command": "ls"}))
        await wait_for(lambda: active_at() != before, "The turn's activity was not recorded")
        advanced.set()

    async with asyncio.TaskGroup() as tasks:
        _ = tasks.create_task(use_a_tool())
        await lane.run(until=advanced.is_set)


async def test_the_note_about_a_turn_belongs_to_that_turn(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    _refuse(writes, "NEW.kind = 'assistant_message'")
    _ = await recover(writes, config)

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.result.provider_turn_id is not None
    [note] = [row for row in _rows(writes) if row.source == "status:failed"]
    assert note.turn_id == turn.turn_key
    assert note.meta.provider_turn_id == turn.result.provider_turn_id


async def test_a_turn_whose_rows_are_refused_is_settled_and_shown_later(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    _refuse(writes, "NEW.kind = 'assistant_message'")

    assert await recover(writes, config) == frozenset()

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.status is ProjectedTurnStatus.COMPLETED
    assert turn.reply_item_id is None
    assert said(writes) == ["First"]
    # The user is told what matters to them; the reason is in the log.
    assert _not_shown_text(writes) == (
        "Part of this turn is not shown yet. It is saved and will appear after the next turn."
    )

    # Nothing changes while the fault lasts.
    before = _revision(writes)
    _ = await recover(writes, config)
    assert _revision(writes) == before

    # The next Host shows the turn at its place, before the turn that came after it.
    _accept_writes(writes)
    _, later = accept_batch(writes, from_user("Later"))
    write_turn(record_path(config), later, "Later", at=record_time() + timedelta(minutes=5))
    _ = await recover(writes, config)
    assert said(writes) == ["First", "First reply", "Later", "Later reply"]
    assert _not_shown(writes) == []
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        shown = read_projected_turn_for_inbox(conn, inbox_id)
    assert shown is not None and shown.reply_item_id is not None
    # Clients cannot drop a row, so the note stays with a source that they hide.
    assert [row.source for row in _rows(writes) if row.item_id.endswith(":not-shown")] == [
        "now_shown"
    ]

    after = _revision(writes)
    _ = await recover(writes, config)
    assert _revision(writes) == after


async def test_a_turn_shown_after_a_later_one_takes_its_place_before_it(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    _, later = accept_batch(writes, from_user("Later"))
    write_turn(record_path(config), later, "Later", at=record_time() + timedelta(minutes=5))
    _refuse(writes, "NEW.payload LIKE '%First reply'")
    _ = await recover(writes, config)
    assert said(writes) == ["First", "Later", "Later reply"]

    _accept_writes(writes)
    _ = await recover(writes, config)
    assert said(writes) == ["First", "First reply", "Later", "Later reply"]


async def test_a_turn_is_shown_once_its_record_can_be_read_again(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("First"))
    record = record_path(config)
    write_turn(record, key, "First")
    _refuse(writes, "NEW.kind = 'assistant_message'")
    _ = await recover(writes, config)
    _accept_writes(writes)
    away = record.rename(home / "away.jsonl")
    _ = await recover(writes, config)
    assert (said(writes), len(_not_shown(writes))) == (["First"], 1)

    _ = away.rename(record)
    _ = await recover(writes, config)
    assert (said(writes), _not_shown(writes)) == (["First", "First reply"], [])


async def test_an_input_is_settled_when_its_row_cannot_change(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id = writes.accept(from_user("Stopped")).receipt.inbox_id
    _refuse(writes, "OLD.inbox_id IS NOT NULL", on="UPDATE")

    lane = LaneRecords(writes, record_time)
    await lane.settle_uncertain(AGENT, frozenset({inbox_id}), undecided=frozenset())

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, inbox_id)
    assert _rows(writes)[0].status is TimelineItemStatus.PENDING
    _accept_writes(writes, on="UPDATE")
    _ = await recover(writes, config)
    assert [row.status for row in _rows(writes) if row.inbox_id == inbox_id] == [
        TimelineItemStatus.COMPLETED
    ]


async def test_a_notice_that_cannot_be_written_leaves_a_word_in_its_place(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    inbox_id = writes.accept(from_user("Unclear")).receipt.inbox_id
    _refuse(writes, "NEW.kind = 'system_note' AND NEW.item_id NOT LIKE '%:not-shown'")
    lane = LaneRecords(writes, record_time)

    async def say() -> None:
        await lane.settle_uncertain(AGENT, frozenset({inbox_id}), undecided=frozenset())
        # An error text can hold what SQLite cannot store as text.
        await lane.note_refusal(AGENT, ValueError("bad \udcff path"))

    await say()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, inbox_id)
    assert [row.payload for row in _rows(writes) if row.source == "status:failed"] == [
        "A notice from the host could not be shown here."
    ] * 2

    # Said again, as for a session that is refused again, it takes the word's place.
    _accept_writes(writes)
    await lane.note_refusal(AGENT, ValueError("bad \udcff path"))
    assert [name.split(":")[0] for name in _not_shown(writes)] == [
        "input-not-rerun",
        "session-refused",
    ]
    assert [name.endswith(":not-shown") for name in _not_shown(writes)] == [True, False]


async def test_a_notice_is_logged_when_not_even_a_word_can_be_written(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    inbox_id = writes.accept(from_user("Unclear")).receipt.inbox_id
    _refuse(writes, "NEW.kind = 'system_note'")
    lane = LaneRecords(writes, record_time)
    logged: list[str] = []
    sink = logger.add(logged.append, level="ERROR", format="{message}")
    try:
        await lane.settle_uncertain(AGENT, frozenset({inbox_id}), undecided=frozenset())
    finally:
        logger.remove(sink)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, inbox_id)
    assert _not_shown(writes) == []
    assert any(f"input-not-rerun:{inbox_id}" in message for message in logged)


async def test_a_turn_is_shown_by_the_next_host_when_nothing_could_be_written(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    record = record_path(config)
    _, first = accept_batch(writes, from_user("First"))
    write_turn(record, first, "First")
    _ = await recover(writes, config)
    for minutes, text in ((5, "Second"), (10, "Third")):
        _, key = accept_batch(writes, from_user(text))
        write_turn(record, key, text, at=record_time() + timedelta(minutes=minutes))
    _refuse(writes, "1")
    _ = await recover(writes, config)
    assert said(writes) == ["First", "First reply", "Second", "Third"]
    assert _not_shown(writes) == []

    _accept_writes(writes)
    _ = await recover(writes, config)
    assert said(writes) == [
        *("First", "First reply", "Second", "Second reply", "Third", "Third reply")
    ]
    after = _revision(writes)
    _ = await recover(writes, config)
    assert _revision(writes) == after


async def test_a_stop_is_told_when_the_last_tool_call_cannot_be_read(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = delivery_writes(home, asyncio.Event())
    inbox_id = killed_during_a_turn(writes, "codex")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "UPDATE timeline_items SET started_at = 'no time' WHERE kind = 'tool_call'"
        )

    await start_next_host(writes, home, "codex", killed_record("codex", inbox_id))

    [note] = stop_notes(writes)
    assert f"inbox #{inbox_id}" in note
    assert "tool call could not be read" in note


async def test_steps_that_cannot_be_closed_do_not_end_the_session(tmp_path: Path) -> None:
    """The end of a turn closes the steps it left open; that is shown, not decided, there."""
    lane = _Lane(tmp_path.resolve())
    _refuse(lane.writes, "NEW.status = 'interrupted'", on="UPDATE")

    def ended() -> bool:
        projection = lane.service._lane(AGENT).projection
        return projection is not None and projection.done()

    await lane.run(
        ToolUse(_TURN, "call", "Bash", {"command": "ls"}),
        TurnFaulted(turn_id=_TURN, error="ended"),
        until=ended,
    )


async def test_a_turn_whose_record_cannot_be_read_is_settled_and_shown_later(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    source = ExternalRecordSource("claude_code", config.provider_home, config.workspace)
    scan = scan_external_record(source, SESSION, (key,), now=record_time())

    def unreadable(_key: object, _input_keys: object) -> None:
        raise OSError("the record is away")

    commit = await record_observations(
        writes,
        system_clock(),
        lambda _agent, _harness: RecordProfile(
            "claude_code", config.provider_home, config.workspace
        ),
        AGENT,
        scan.turns,
        (),
        analyses=RecordAnalysisBatch(unreadable),
    )

    assert commit.gaps == ()
    assert [turn.inbox_ids for turn in commit.turns] == [(inbox_id,)]
    assert "the record is away" not in _not_shown_text(writes)
    _ = await recover(writes, config)
    assert (said(writes), _not_shown(writes)) == (["First", "First reply"], [])


async def test_a_turn_that_cannot_be_recorded_is_neither_settled_nor_shown(tmp_path: Path) -> None:
    """Only the timeline may fail quietly: what decides the input still fails as a whole."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "CREATE TRIGGER refused_turn BEFORE INSERT ON host_projected_turns "
            "BEGIN SELECT RAISE(ABORT, 'the turn is refused'); END"
        )

    with pytest.raises(IntegrityError, match="the turn is refused"):
        _ = await recover(writes, config)

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not is_settled(conn, inbox_id)
    assert (said(writes), _not_shown(writes)) == (["First"], [])


async def test_a_gap_of_the_record_that_cannot_be_written_leaves_a_word(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    gap = projection_gap(
        "claude_code", SESSION, "record:1", "a damaged row", record_time(), input_keys=()
    )
    _refuse(writes, "NEW.source = 'projection_gap'")

    async def report() -> None:
        _ = await record_observations(
            writes, system_clock(), lambda _agent, _harness: None, AGENT, (), (gap,)
        )

    await report()
    assert _not_shown_text(writes) == "A notice from the host could not be shown here."
    # Every read of the record reports the gap again.
    _accept_writes(writes)
    await report()
    assert _not_shown(writes) == []
    assert "projection_gap" in {row.source for row in _rows(writes)}


# Answers as `meiva-harness --records` for one committed turn.
_MEIVA_HARNESS = """#!{python}
import json, sys
request = json.loads(sys.stdin.buffer.readline())
turn = json.loads({turn!r})
print(json.dumps({{
    "version": 3, "type": "record_batch", "agent": request["agent"],
    "thread_id": request["thread_id"], "calls": [], "unreadable_calls": None,
    "turns": [turn] if turn["ref"] in request["turn_refs"] else [],
    "consumed_without_final": [], "unreadable": [], "missing_input_keys": [],
    "missing_turn_refs": [ref for ref in request["turn_refs"] if ref != turn["ref"]],
}}))
"""


async def test_a_turn_is_shown_from_the_record_of_the_harness_that_ran_it(tmp_path: Path) -> None:
    """The Agent runs on Claude Code now; the missing turn ran on the Meiva Harness."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    turn = CommittedTurn(
        ref=TurnRef(session_id=str(AGENT), turn_id="2", checkpoint_id="checkpoint"),
        status="completed",
        started_at=None,
        ended_at=record_time(),
        inputs=(),
        reply="from the Meiva Harness",
        items=(),
        context=None,
    )
    _refuse(writes, "NEW.kind = 'assistant_message'")
    _ = await record_observations(
        writes,
        system_clock(),
        lambda _agent, _harness: RecordProfile("meiva"),
        AGENT,
        (observe_meiva_turn(turn),),
        (),
    )
    assert (said(writes), len(_not_shown(writes))) == ([], 1)
    _accept_writes(writes)

    executable = home / "meiva-harness"
    script = _MEIVA_HARNESS.format(python=sys.executable, turn=turn.model_dump_json())
    _ = executable.write_text(script, encoding="utf-8")
    executable.chmod(0o755)
    driver, clock = record_driver(writes, config), system_clock()
    meiva = meiva_config(home, executable)
    driver.meiva = MeivaHarnessSessions(
        lambda _agent: meiva, writes, clock=clock, input_context=input_context(writes, clock)
    )
    _ = await driver.catch_up(AGENT, _nobody_publishes)

    assert (said(writes), _not_shown(writes)) == (["from the Meiva Harness"], [])


async def test_a_turn_without_any_trace_is_shown_although_a_later_one_was(tmp_path: Path) -> None:
    """Neither its reply nor the note about it could be written; the turn after it could."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    first_id, first = accept_batch(writes, from_user("First"))
    _, later = accept_batch(writes, from_user("Later"))
    write_turn(record_path(config), first, "First")
    write_turn(record_path(config), later, "Later", at=record_time() + timedelta(minutes=5))
    _refuse(writes, "NEW.payload LIKE '%First reply' OR NEW.item_id GLOB '*:not-shown'")
    _ = await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, first_id)
    assert (said(writes), _not_shown(writes)) == (["First", "Later", "Later reply"], [])

    _accept_writes(writes)
    _ = await recover(writes, config)
    assert said(writes) == ["First", "First reply", "Later", "Later reply"]


async def test_a_request_to_resend_a_reply_that_is_refused_is_made_later(tmp_path: Path) -> None:
    """The reply has no marker, so nobody sees it. Its turn is settled without the request."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First", marker="")
    _refuse(writes, "NEW.source = 'reply_visibility'")

    def requests() -> int:
        return [row.source for row in _rows(writes)].count("reply_visibility")

    driver = running_driver(writes, config)
    _ = await driver.startup(AGENT)
    with pytest.raises(ExceptionGroup):
        _ = await driver.catch_up(AGENT, _nobody_publishes)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, inbox_id)
    assert requests() == 0

    _accept_writes(writes)
    for _time in range(2):
        _ = await driver.catch_up(AGENT, _nobody_publishes)
        assert requests() == 1


async def test_an_input_shown_late_stands_before_its_reply_and_names_its_turn(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, later = accept_batch(writes, from_user("Later"))
    # It waits behind the row of the later turn, and could not leave its place when it was read.
    first_id = writes.accept(from_user("First")).receipt.inbox_id
    first = combined_input_key(AGENT, [first_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        at = record_time().isoformat()
        record_delivery_batch(conn, first, [first_id], agent=AGENT, created_at=at)
    write_turn(record_path(config), first, "First")
    write_turn(record_path(config), later, "Later", at=record_time() + timedelta(minutes=5))
    _refuse(writes, f"OLD.inbox_id = {first_id}", on="UPDATE")
    _ = await recover(writes, config)
    assert _not_shown(writes) != []

    _accept_writes(writes, on="UPDATE")
    _ = await recover(writes, config)
    assert said(writes) == ["First", "First reply", "Later", "Later reply"]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        row = TimelineStoreV4().get_item_by_inbox_id(conn, first_id)
        turn = read_projected_turn_for_inbox(conn, first_id)
    assert row is not None and turn is not None
    assert (row.turn_id, row.status) == (turn.turn_key, TimelineItemStatus.COMPLETED)


async def _hidden_first_turn(home: Path) -> tuple[HostLocalWrites, HostHarnessConfig]:
    """A settled turn whose reply the timeline refused, and that nothing refuses any more."""
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("First"))
    write_turn(record_path(config), key, "First")
    _refuse(writes, "NEW.kind = 'assistant_message'")
    _ = await recover(writes, config)
    _accept_writes(writes)
    assert (said(writes), len(_not_shown(writes))) == (["First"], 1)
    return writes, config


async def test_a_running_reply_keeps_its_revision_while_an_older_turn_is_missing(
    tmp_path: Path,
) -> None:
    """Whoever watches a reply appends to the revision they have; rows move between turns only."""
    writes, config = await _hidden_first_turn(tmp_path.resolve())
    driver, lane = record_driver(writes, config), LaneRecords(writes, record_time)
    at = record_time().isoformat()
    turn = OpenTurn("claude_code", "session", "running", at, at)
    await lane.open_turn(AGENT, turn)
    assert await driver.catch_up(AGENT, _nobody_publishes)
    assert said(writes) == ["First"]

    live = await lane.open_reply(
        AGENT,
        "live",
        turn_id="running",
        provider_turn=ProviderTurn("session", "running"),
        harness=Harness.CLAUDE_CODE,
    )
    assert live is not None
    # A record that is read meanwhile can already close the turn on whose reply text still comes.
    await lane.end_turn(AGENT, turn.provider_turn)
    assert await driver.catch_up(AGENT, lambda: True)
    assert [row for row in _rows(writes) if row.item_id == "live"] == [live]

    assert await driver.catch_up(AGENT, _nobody_publishes)
    assert said(writes)[:2] == ["First", "First reply"]
    assert not await driver.catch_up(AGENT, _nobody_publishes)


async def test_a_row_that_nobody_publishes_any_more_holds_nothing_up(tmp_path: Path) -> None:
    """The draft of a reply stayed open: its turn could not be shown and its steps not closed."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    first_id, key = accept_batch(writes, from_user("First"))
    lane = LaneRecords(writes, record_time)
    left = await lane.open_reply(
        AGENT,
        "left",
        turn_id="ended",
        provider_turn=ProviderTurn("session", "ended"),
        harness=Harness.CLAUDE_CODE,
    )
    assert left is not None
    write_turn(record_path(config), key, "First")
    driver = record_driver(writes, config)
    for on in ("INSERT", "UPDATE"):
        _refuse(writes, "1", on=on)
    _ = await driver.startup(AGENT)
    with pytest.raises(IntegrityError, match="the timeline is refused"):
        _ = await lane.close_steps(AGENT, None)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, first_id)
    # It cannot be closed yet, which is no error either.
    assert await driver.catch_up(AGENT, _nobody_publishes)
    for on in ("INSERT", "UPDATE"):
        _accept_writes(writes, on=on)

    assert await driver.catch_up(AGENT, lambda: True)
    assert [row for row in _rows(writes) if row.item_id == "left"] == [left]
    assert await driver.catch_up(AGENT, _nobody_publishes)
    # The draft stands where it was opened, before the reply that is only shown now.
    assert said(writes) == ["First", "", "First reply"]
    [closed] = [row for row in _rows(writes) if row.item_id == "left"]
    assert closed.status is TimelineItemStatus.INTERRUPTED
    assert not await driver.catch_up(AGENT, _nobody_publishes)


async def test_a_turn_is_settled_while_the_record_of_an_older_one_is_read(tmp_path: Path) -> None:
    writes, config = await _hidden_first_turn(tmp_path.resolve())
    driver = record_driver(writes, config)
    reading, release, profile_for = Event(), Event(), driver.profile_for

    def slow(agent: UUID, harness: str) -> RecordProfile | None:
        reading.set()
        assert release.wait(5)
        return profile_for(agent, harness)

    driver.profile_for = slow
    late = asyncio.create_task(driver.catch_up(AGENT, _nobody_publishes))
    try:
        assert await asyncio.to_thread(reading.wait, 5)
        later_id, later = accept_batch(writes, from_user("Later"))
        write_turn(record_path(config), later, "Later", at=record_time() + timedelta(minutes=5))
        _ = await record_driver(writes, config).startup(AGENT)
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert is_settled(conn, later_id)
        assert said(writes) == ["First", "Later", "Later reply"]
    finally:
        release.set()
    assert await late
    assert said(writes) == ["First", "First reply", "Later", "Later reply"]


class _HangingCatchUp(OrderDriver):
    """The timeline never catches up."""

    def __init__(self, session: GapSession) -> None:
        super().__init__(session)
        self.begun = 0
        self.publishing: Callable[[], bool] = _nobody_publishes

    @override
    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        self.begun, self.publishing = self.begun + 1, publishing
        await asyncio.Event().wait()
        return True


async def test_a_lane_never_waits_for_its_timeline_to_catch_up(tmp_path: Path) -> None:
    wake, stop = asyncio.Event(), asyncio.Event()
    writes, session = delivery_writes(tmp_path.resolve(), wake), GapSession()
    driver = _HangingCatchUp(session)
    service = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "selection")
    worker = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    try:
        await wait_for(lambda: driver.begun == 1, "The timeline did not begin to catch up")
        assert not driver.publishing()
        _ = accept(writes, "go", InboxDelivery.STEER)
        await wait_for(lambda: bool(session.delivered_keys), "The turn waited")
        await session.confirm_in_context(_TURN, session.delivered_keys)
        await wait_for(driver.publishing, "The timeline does not learn of the running turn")
        # What a switch of the harness waits for.
        await asyncio.wait_for(service.quiesce(AGENT), 5)
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, 5)
    assert driver.begun == 1


async def test_an_idle_lane_tries_a_failed_catch_up_again(tmp_path: Path) -> None:
    class _FailsOnce(OrderDriver):
        begun = 0

        @override
        async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
            self.begun += 1
            if self.begun == 1:
                raise OSError("database is locked")
            return False

    wake, stop = asyncio.Event(), asyncio.Event()
    writes = delivery_writes(tmp_path.resolve(), wake)
    driver = _FailsOnce(GapSession())
    service = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "selection")
    worker = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    try:
        await wait_for(lambda: driver.begun == 2, "The timeline did not catch up again")
    finally:
        stop.set()
        wake.set()
        await asyncio.wait_for(worker, 5)


async def test_a_lane_catches_up_once_the_record_of_a_turn_is_projected(tmp_path: Path) -> None:
    """Until then the rows that the turn left open are still its own."""
    seen: list[tuple[str, bool]] = []

    class _Looks(OrderDriver):
        @override
        async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
            seen.append(("look", lane.service.busy(agent) or publishing()))
            return False

        @override
        async def project(
            self,
            agent: UUID,
            session: HarnessSession,
            *,
            writer_alive: bool,
            terminal: Terminal | None,
            submitted: tuple[HarnessTurn, ...],
        ) -> RecordDrain:
            await asyncio.sleep(0.05)
            seen.append(("project", lane.service._lane(agent).publishing))
            return await super().project(
                agent, session, writer_alive=writer_alive, terminal=terminal, submitted=submitted
            )

    lane = _Lane(tmp_path.resolve(), _Looks)
    await lane.run(
        ToolUse(_TURN, "call", "Bash", {"command": "ls"}),
        TurnFaulted(turn_id=_TURN, error="ended"),
        until=lambda: ("look", False) in seen,
    )
    assert seen[:2] == [("project", True), ("look", False)]
