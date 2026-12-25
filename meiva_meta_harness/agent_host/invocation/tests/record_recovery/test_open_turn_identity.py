"""The open turn goes only with its own end, whatever else is recorded while it runs."""

from datetime import timedelta
from pathlib import Path

import pytest

from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProviderTurn,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import OpenTurn, read_open_turn
from meiva_meta_harness.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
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
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

_LAST = ProjectedTurnResult(harness="claude_code", session_id="session", provider_turn_id="turn-1")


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
