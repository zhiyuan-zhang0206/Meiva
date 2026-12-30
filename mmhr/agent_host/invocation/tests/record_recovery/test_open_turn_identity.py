"""The open turn goes only with its own end, whatever else is recorded while it runs."""

from datetime import timedelta
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import pytest

from base.api_contracts.conversation.timeline.timeline_v4 import TimelineItemStatus, TimelineItemV4
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.antigravity import AntigravityConfig
from base.lm.harness.base_session import BaseHarnessSession, SessionBinding
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProviderTurn,
    TurnObservation,
    result_turn_key,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    write_projection,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from mmhr.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    read_open_turn,
    record_open_turn,
)
from mmhr.agent_host.invocation.settlement.turn_rows import later_turns
from mmhr.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
    QueuedLane,
    accept_batch,
    from_user,
    record_config,
    record_host,
    record_path,
    record_time,
    recover,
    write_turn,
)
from mmhr.domain.inbox.sqlite_store import read_inbound_facts
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.mapping import timeline_item_write_from_item
from mmhr.domain.timeline.v4_store import TimelineStoreV4

_LAST = ProjectedTurnResult(harness="claude_code", session_id="session", provider_turn_id="turn-1")
_RESUMED_SESSION = "resumed-session"


def _at(minute: int) -> str:
    return (record_time() + timedelta(minutes=minute)).isoformat()


def _open(writes: HostLocalWrites) -> OpenTurn | None:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return read_open_turn(conn)


def _record_last(writes: HostLocalWrites) -> None:
    """The record of the last turn, which ended after five minutes, is read."""
    observation = TurnObservation(
        _LAST,
        ProjectedTurnStatus.COMPLETED,
        origin="harness",
        started_at=_at(0),
        ended_at=_at(5),
    )
    evidence = TurnEvidencePlan((), has_reply=False, reply_mode="naive", reply_text=None)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(conn, observation, evidence, now=record_time())


@pytest.mark.parametrize(
    ("running", "started"),
    [
        (ProviderTurn("next session", "turn-1"), 6),
        (ProviderTurn("session", "turn-2"), 5),
        (ProviderTurn("session", "turn-2"), 4),
    ],
    ids=["same name in the next session", "began as the last one ended", "began before that"],
)
async def test_the_record_of_the_last_turn_leaves_the_running_one_open(
    tmp_path: Path, running: ProviderTurn, started: int
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_user("Next"))
    turn = OpenTurn(
        "claude_code",
        running.session_id,
        running.provider_turn_id,
        _at(started),
        _at(started),
        (inbox_id,),
    )
    await LaneRecords(writes, record_time).open_turn(AGENT, turn)
    _record_last(writes)
    assert _open(writes) == turn

    # The Host dies. The next one tells the Agent of the turn that this cut short.
    write_turn(record_path(config), key, "Next", closed=False)
    _ = await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        [note] = read_inbound_facts(conn, AGENT, after_id=inbox_id, limit=8)
    assert f"inbox #{inbox_id}" in note.content


async def test_a_turn_ends_with_its_record_or_with_the_word_of_its_lane(tmp_path: Path) -> None:
    writes = record_host(tmp_path.resolve(), QueuedLane())
    lane = LaneRecords(writes, record_time)
    turn = OpenTurn("claude_code", _LAST.session_id, _LAST.provider_turn_id, _at(0), _at(0))
    await lane.open_turn(AGENT, turn)
    _record_last(writes)
    assert _open(writes) is None

    # A harness that names the turn otherwise in its record: only the lane knows that it ended.
    live = OpenTurn("claude_code", "session", "live", _at(0), _at(0))
    await lane.open_turn(AGENT, live)
    _record_last(writes)
    await lane.end_turn(AGENT, ProviderTurn("next session", "live"))
    assert _open(writes) == live
    await lane.end_turn(AGENT, ProviderTurn("session", "live"))
    assert _open(writes) is None


async def test_an_open_turn_with_the_record_name_is_its_own_turn(tmp_path: Path) -> None:
    writes = record_host(tmp_path.resolve(), QueuedLane())
    _record_last(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_open_turn(conn, OpenTurn("claude_code", _LAST.session_id, "turn-1", _at(0), _at(0)))
        assert later_turns(conn, result_turn_key(_LAST)) == ()


def _legacy_row(conn: Connection, sequence: int) -> TimelineItemV4:
    """The old live writer stored a local counter in the metadata and a UUID as the turn ID."""
    item = TimelineItem(
        item_id=f"old-reply-{sequence}",
        kind="assistant_message",
        payload=f"Old reply {sequence}",
        created_at=_at(-5 * 24 * 60 + sequence),
    )
    return TimelineStoreV4().upsert_item(
        conn,
        timeline_item_write_from_item(
            item,
            item_id=item.item_id,
            turn_id=str(UUID(int=sequence)),
            harness=Harness.ANTIGRAVITY,
            session_id=_RESUMED_SESSION,
            provider_turn_id=f"turn-{sequence}",
        ),
    )


@pytest.mark.parametrize("turn_number", [1, 9])
async def test_record_projection_after_adapter_restart_keeps_legacy_rows_in_place(
    tmp_path: Path, turn_number: int
) -> None:
    writes = record_host(tmp_path.resolve(), QueuedLane())
    store = TimelineStoreV4()
    config = AntigravityConfig(cwd=tmp_path)
    before_restart = BaseHarnessSession(config, binding=SessionBinding(), clock=system_clock())
    previous_ids = {before_restart._mint_turn_id() for _ in range(turn_number)}
    resumed = BaseHarnessSession(config, binding=SessionBinding(), clock=system_clock())
    live_id = [resumed._mint_turn_id() for _ in range(turn_number)][-1]

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        history = [_legacy_row(conn, sequence) for sequence in (1, 9)]
    inbox_id = writes.accept(from_user("New input")).receipt.inbox_id
    delivery_key = combined_input_key(AGENT, [inbox_id])
    opened = OpenTurn("antigravity", _RESUMED_SESSION, live_id, _at(0), _at(0), (inbox_id,))
    observation = TurnObservation(
        ProjectedTurnResult(
            harness="antigravity", session_id=_RESUMED_SESSION, provider_turn_id="agy:71"
        ),
        ProjectedTurnStatus.COMPLETED,
        origin="input",
        input_keys=(delivery_key,),
        started_at=_at(0),
        ended_at=_at(1),
    )
    evidence = TurnEvidencePlan((), has_reply=True, reply_mode="naive", reply_text="New reply")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, delivery_key, [inbox_id], agent=AGENT, created_at=_at(0))
        record_open_turn(conn, opened)
        waiting = store.get_item_by_inbox_id(conn, inbox_id)
        assert waiting is not None and waiting.status is TimelineItemStatus.PENDING

        # RecordChanged can publish while the delivery lane still has the live turn open.
        _ = write_projection(conn, observation, evidence, now=record_time())

        rows = store.read_page(conn, limit=10).items
        assert [row.payload for row in rows] == [
            "Old reply 1",
            "Old reply 9",
            "New input",
            "New reply",
        ]
        assert list(rows[:2]) == history
        assert read_open_turn(conn) == opened
    assert live_id not in previous_ids
