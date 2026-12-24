"""Whatever a turn showed while it ran, its projection ends in the order of the record."""

from datetime import datetime, timedelta
from itertools import product
from pathlib import Path
from sqlite3 import Connection

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.timeline_v4 import (
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.values import TimelineItem
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    show_turn,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    record_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import unpublished_turns
from meiva_meta_harness.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
    QueuedLane,
    accept_batch,
    from_user,
    record_host,
    record_time,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.timeline.mapping import timeline_item_write_from_item
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

_PARTS = ("thought", "call", "aside", "reply")
_KINDS = {"thought": "reasoning", "call": "tool_call"}


def _at(minute: int) -> datetime:
    return record_time() + timedelta(minutes=minute)


def _step(name: str) -> TimelineItem:
    return TimelineItem.model_validate(
        {"item_id": name, "kind": _KINDS.get(name, "assistant_message"), "payload": name}
    )


def _evidence(*names: str) -> TurnEvidencePlan:
    return TurnEvidencePlan(
        tuple(map(_step, names)), has_reply=True, reply_mode="naive", reply_text=names[-1]
    )


def _project(
    conn: Connection, turn: str, minute: int, *names: str, session: str = "session", key: str = ""
) -> None:
    observation = TurnObservation(
        ProjectedTurnResult(harness="antigravity", session_id=session, provider_turn_id=turn),
        ProjectedTurnStatus.COMPLETED,
        input_keys=(key,) if key else (),
        origin="input" if key else "harness",
        started_at=_at(minute).isoformat(),
        ended_at=_at(minute + 1).isoformat(),
    )
    _ = write_projection(conn, observation, _evidence(*names), now=_at(minute + 1))


def _show_live(
    conn: Connection,
    turn: str,
    name: str,
    status: TimelineItemStatus = TimelineItemStatus.COMPLETED,
) -> TimelineItemV4:
    return TimelineStoreV4().upsert_item(
        conn,
        timeline_item_write_from_item(
            _step(name),
            item_id=name,
            turn_id=f"live {turn}",
            status=status,
            harness=Harness.ANTIGRAVITY,
            provider_turn_id=turn,
        ),
    )


def _rows(conn: Connection) -> tuple[TimelineItemV4, ...]:
    return TimelineStoreV4().read_page(conn, limit=100).items


def _shown(conn: Connection) -> list[str]:
    """The rows in order, without the notes that clients hide."""
    return [row.payload for row in _rows(conn) if row.source != "now_shown"]


def _catch_up(conn: Connection) -> list[ProjectedTurn]:
    turns = list(unpublished_turns(conn))
    for turn in turns:
        _ = show_turn(conn, turn, _evidence(*_PARTS), now=_at(9))
    return turns


def _begin_next(conn: Connection, next_turn: str) -> list[TimelineItemV4]:
    """What a turn shows that came after the one to be projected."""
    if next_turn == "none":
        return []
    if next_turn == "over":
        _project(conn, "t2", 4, "later")
        return []
    at = _at(4).isoformat()
    record_open_turn(conn, OpenTurn("antigravity", None, "t2", at, at))
    streams = next_turn == "streams"
    status = TimelineItemStatus.STREAMING if streams else TimelineItemStatus.COMPLETED
    return [_show_live(conn, "t2", "later", status)]


@pytest.mark.parametrize("next_turn", ["none", "over", "runs", "streams"])
@pytest.mark.parametrize("live", tuple(product((True, False), repeat=len(_PARTS))))
async def test_a_projection_restores_the_record_whatever_was_shown_live(
    tmp_path: Path, live: tuple[bool, ...], next_turn: str
) -> None:
    writes = record_host(tmp_path.resolve(), QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _project(conn, "t0", 0, "before")
        for name, shown in zip(_PARTS, live, strict=True):
            if shown:
                _ = _show_live(conn, "t1", name)
        watched = _begin_next(conn, next_turn)

        _project(conn, "t1", 2, *_PARTS)

        if next_turn == "streams":
            assert [row for row in _rows(conn) if row.item_id == "later"] == watched
            assert bool(unpublished_turns(conn)) is not all(live)
            _project(conn, "t2", 4, "later")
            _ = _catch_up(conn)
        later = [] if next_turn == "none" else ["later"]
        assert _shown(conn) == ["before", *_PARTS, *later]
        assert not unpublished_turns(conn)


async def test_a_turn_goes_after_an_equally_named_one_of_an_earlier_session(tmp_path: Path) -> None:
    """The turns of Antigravity are named by their place in the record of their session."""
    writes = record_host(tmp_path.resolve(), QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _project(conn, "agy:0", 0, "first", session="one")
        _project(conn, "agy:0", 4, "third", session="two")
        _project(conn, "agy:9", 2, "second", session="one")
        assert _shown(conn) == ["first", "second", "third"]


@pytest.mark.parametrize("next_turn", ["none", "over", "runs", "streams"])
@pytest.mark.parametrize("live", [(), ("thought",), ("reply",)], ids=" ".join)
async def test_the_note_about_a_turn_holds_its_place(
    tmp_path: Path, live: tuple[str, ...], next_turn: str
) -> None:
    writes = record_host(tmp_path.resolve(), QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for name in live:
            _ = _show_live(conn, "t1", name)
        watched = _begin_next(conn, next_turn)
        _ = conn.execute(
            "CREATE TRIGGER refused BEFORE INSERT ON timeline_items "
            "WHEN NEW.item_id = 'call' BEGIN SELECT RAISE(ABORT, 'refused'); END"
        )
        _project(conn, "t1", 2, *_PARTS)
        _ = conn.execute("DROP TRIGGER refused")

        [note] = [row.payload for row in _rows(conn) if row.source == "status:failed"]
        later = [] if next_turn == "none" else ["later"]
        if next_turn == "streams":
            assert [row for row in _rows(conn) if row.item_id == "later"] == watched
            _project(conn, "t2", 4, "later")
        else:
            assert _shown(conn) == [*live, note, *later]
        _ = _catch_up(conn)
        assert _shown(conn) == [*_PARTS, *later]
        assert not unpublished_turns(conn)


async def test_a_step_stays_behind_the_input_that_the_next_turn_takes_up_again(
    tmp_path: Path,
) -> None:
    """The Host stopped the first turn and gave its input to the one that runs now."""
    writes = record_host(tmp_path.resolve(), QueuedLane())
    inbox_id, key = accept_batch(writes, from_user("asked"))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        at = _at(4).isoformat()
        record_open_turn(conn, OpenTurn("antigravity", None, "t2", at, at, (inbox_id,)))
        _ = _show_live(conn, "t2", "later")
        _project(conn, "t1", 2, *_PARTS, key=key)
        assert _shown(conn) == ["asked", *_PARTS, "later"]
