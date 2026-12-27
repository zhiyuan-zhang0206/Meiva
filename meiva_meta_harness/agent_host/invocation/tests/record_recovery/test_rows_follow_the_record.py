"""Whatever a turn showed while it ran, its projection ends in the order of the record."""

from dataclasses import replace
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
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    scan_external_record,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.lane_records import (
    LaneRecords,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.startup import (
    record_observations,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnFailure,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    ProviderTurn,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    NO_EVIDENCE,
    RecordProfile,
    TurnEvidencePlan,
    show_turn,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    read_open_turn,
    record_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import unpublished_turns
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
    write_turn,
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
    *,
    session: str | None = "session",
) -> TimelineItemV4:
    return TimelineStoreV4().upsert_item(
        conn,
        timeline_item_write_from_item(
            _step(name),
            item_id=name,
            turn_id=f"live {turn}",
            status=status,
            harness=Harness.ANTIGRAVITY,
            session_id=session,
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
    record_open_turn(conn, OpenTurn("antigravity", "session", "t2", at, at))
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


@pytest.mark.parametrize("session", ["one", None], ids=["named", "from an older release"])
async def test_a_turn_goes_after_an_equally_named_one_of_an_earlier_session(
    tmp_path: Path, session: str | None
) -> None:
    """The turns of Antigravity are named by their place in the record of their session. A row that
    the record does not have keeps the name it got while the turn ran."""
    writes = record_host(tmp_path.resolve(), QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = _show_live(conn, "agy:0", "alone", TimelineItemStatus.INTERRUPTED, session=session)
        _project(conn, "agy:0", 0, "first", session="one")
        _project(conn, "agy:0", 4, "third", session="two")
        _project(conn, "agy:9", 2, "second", session="one")
        assert _shown(conn) == ["alone", "first", "second", "third"]
        # Also when the later turn of that name still runs.
        at = _at(8).isoformat()
        record_open_turn(conn, OpenTurn("antigravity", "three", "agy:0", at, at))
        _ = _show_live(conn, "agy:0", "running", session="three")
        _project(conn, "agy:9", 6, "fourth", session="two")
        assert _shown(conn) == ["alone", "first", "second", "third", "fourth", "running"]


async def test_the_waiting_input_of_the_next_turn_holds_no_place(tmp_path: Path) -> None:
    """The next turn is open, and its session has not confirmed yet that it read the input."""
    writes = record_host(tmp_path.resolve(), QueuedLane())
    inbox_id = writes.accept(from_user("queued")).receipt.inbox_id
    key = combined_input_key(AGENT, [inbox_id])
    at = _at(4).isoformat()
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, key, [inbox_id], agent=AGENT, created_at=at)
        _project(conn, "t0", 0, "before")
        record_open_turn(conn, OpenTurn("antigravity", "session", "t2", at, at, (inbox_id,)))
        _project(conn, "t1", 2, *_PARTS)
    _ = await LaneRecords(writes, record_time).mark_delivered(AGENT, [inbox_id])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _project(conn, "t2", 4, "later", key=key)
        assert _shown(conn) == ["before", *_PARTS, "queued", "later"]


_KNOWN = {"both": (True, True), "start": (True, False), "end": (False, True)}


@pytest.mark.parametrize("pause", [0, 1], ids=["at once", "after a pause"])
@pytest.mark.parametrize("second", _KNOWN)
@pytest.mark.parametrize("first", _KNOWN)
async def test_what_is_known_of_the_times_orders_two_turns(
    tmp_path: Path, first: str, second: str, pause: int
) -> None:
    """The first turn is recorded last."""
    writes = record_host(tmp_path.resolve(), QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for name, began, known in (("second", 4 + pause, second), ("first", 2, first)):
            starts, ends = _KNOWN[known]
            observation = TurnObservation(
                ProjectedTurnResult(
                    harness="antigravity", session_id="session", provider_turn_id=name
                ),
                ProjectedTurnStatus.COMPLETED,
                origin="harness",
                started_at=_at(began).isoformat() if starts else None,
                ended_at=_at(began + 2).isoformat() if ends else None,
            )
            _ = write_projection(conn, observation, _evidence(name), now=_at(9))
        assert _shown(conn) == ["first", "second"]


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
        record_open_turn(conn, OpenTurn("antigravity", "session", "t2", at, at, (inbox_id,)))
        _ = _show_live(conn, "t2", "later")
        _project(conn, "t1", 2, *_PARTS, key=key)
        assert _shown(conn) == ["asked", *_PARTS, "later"]


def _ended(status: ProjectedTurnStatus) -> TurnObservation:
    return TurnObservation(
        ProjectedTurnResult(harness="antigravity", session_id="session", provider_turn_id="t1"),
        status,
        origin="harness",
        failure_reason=(
            ProjectedTurnFailure.PROVIDER_FAILED if status is ProjectedTurnStatus.FAILED else None
        ),
        started_at=_at(2).isoformat(),
        ended_at=_at(3).isoformat(),
    )


_AGAIN = {
    "a reply that is a step": (ProjectedTurnStatus.COMPLETED, _evidence(*_PARTS)),
    "a reply that is no step": (
        ProjectedTurnStatus.COMPLETED,
        replace(_evidence(*_PARTS), reply_text="another"),
    ),
    "no reply": (ProjectedTurnStatus.COMPLETED, replace(_evidence(*_PARTS), has_reply=False)),
    "a failure": (ProjectedTurnStatus.FAILED, NO_EVIDENCE),
    "an interruption": (ProjectedTurnStatus.INTERRUPTED, NO_EVIDENCE),
}


@pytest.mark.parametrize("next_turn", ["none", "over", "runs"])
@pytest.mark.parametrize("live", [(), ("thought", "aside"), _PARTS], ids=["none", "some", "all"])
@pytest.mark.parametrize("ended", _AGAIN)
async def test_a_turn_that_is_shown_again_moves_no_row(
    tmp_path: Path, ended: str, live: tuple[str, ...], next_turn: str
) -> None:
    """A turn that left the user without a reply is shown once more when it is looked into."""
    status, evidence = _AGAIN[ended]
    writes = record_host(tmp_path.resolve(), QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _project(conn, "t0", 0, "before")
        for name in live:
            _ = _show_live(conn, "t1", name)
        _ = _begin_next(conn, next_turn)
        turn = write_projection(conn, _ended(status), evidence, now=_at(3))
        assert isinstance(turn, ProjectedTurn)
        rows = _rows(conn)

        assert show_turn(conn, turn, evidence, now=_at(9)) == turn

        assert _rows(conn) == rows


def _failed_harness_turn(turn: str, minute: int, detail: str) -> TurnObservation:
    return TurnObservation(
        ProjectedTurnResult(harness="claude_code", session_id=SESSION, provider_turn_id=turn),
        ProjectedTurnStatus.FAILED,
        origin="harness",
        failure_reason=ProjectedTurnFailure.PROVIDER_FAILED,
        failure_detail=detail,
        started_at=_at(minute).isoformat(),
        ended_at=_at(minute + 1).isoformat(),
    )


def _show_claude_live(
    conn: Connection,
    item_id: str,
    payload: str,
    *,
    provider_turn_id: str,
    status: TimelineItemStatus = TimelineItemStatus.COMPLETED,
) -> TimelineItemV4:
    step = TimelineItem.model_validate(
        {"item_id": item_id, "kind": "assistant_message", "payload": payload}
    )
    return TimelineStoreV4().upsert_item(
        conn,
        timeline_item_write_from_item(
            step,
            item_id=item_id,
            turn_id=f"live:{provider_turn_id}",
            status=status,
            harness=Harness.CLAUDE_CODE,
            session_id=SESSION,
            provider_turn_id=provider_turn_id,
        ),
    )


async def test_batch_projection_places_earlier_failed_turn_before_later_input_turn(
    tmp_path: Path,
) -> None:
    """When one batch holds an earlier failed harness turn and a later closed input turn whose
    live reply uses a different provider_turn_id, settling the batch first places the earlier
    turn before the later turn's input and reply rows."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, key = accept_batch(writes, from_user("Second"))
    write_turn(record_path(config), key, "Second", at=_at(2))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = _show_claude_live(
            conn, "live-reply", "live second reply", provider_turn_id="live-second"
        )
        assert read_open_turn(conn) is None
    source = ExternalRecordSource("claude_code", config.provider_home, config.workspace)
    [new_turn] = scan_external_record(source, SESSION, (key,), now=_at(3)).turns
    assert new_turn.result.provider_turn_id != "live-second"
    old_turn = _failed_harness_turn("old-harness", 0, "old harness failed")
    profile = RecordProfile("claude_code", config.provider_home, config.workspace)

    commit = await record_observations(
        writes, system_clock(), lambda _a, _h: profile, AGENT, (old_turn, new_turn), ()
    )

    assert commit.gaps == ()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not unpublished_turns(conn)
        shown = _shown(conn)
    assert shown.index("old harness failed") < shown.index("Second")
    assert shown.index("Second") < shown.index("live second reply")


async def test_batch_projection_orders_two_harness_turns_when_later_has_live_row(
    tmp_path: Path,
) -> None:
    """Two harness-origin turns in one batch stay in record order when the later turn already has
    a live row with the same provider_turn_id and host_open_turn is closed."""
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = _show_claude_live(conn, "new-live", "new live", provider_turn_id="new-harness")
        assert read_open_turn(conn) is None
    old_turn = _failed_harness_turn("old-harness", 0, "old failed")
    new_turn = _failed_harness_turn("new-harness", 2, "new failed")
    profile = RecordProfile("claude_code", home / "claude", home / "workspace")

    commit = await record_observations(
        writes, system_clock(), lambda _a, _h: profile, AGENT, (old_turn, new_turn), ()
    )

    assert commit.gaps == ()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not unpublished_turns(conn)
        assert _shown(conn) == ["old failed", "new live", "new failed"]


async def test_batch_projection_orders_across_replay_chunk_boundary(tmp_path: Path) -> None:
    """An earlier turn in chunk 0 sees a later turn in chunk 1 because settling runs across the
    whole batch before any turn is shown."""
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    # Exceeds startup._REPLAY_CHUNK_SIZE (32) so turn 0 and the last turn land in different chunks.
    total = 34
    turns = tuple(
        _failed_harness_turn(f"turn-{idx:02d}", idx * 2, f"turn-{idx:02d}") for idx in range(total)
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = _show_claude_live(
            conn, "live-last", "live last", provider_turn_id=f"turn-{total - 1:02d}"
        )
        assert read_open_turn(conn) is None
    profile = RecordProfile("claude_code", home / "claude", home / "workspace")

    commit = await record_observations(
        writes, system_clock(), lambda _a, _h: profile, AGENT, turns, ()
    )

    assert commit.gaps == ()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not unpublished_turns(conn)
        shown = _shown(conn)
    assert shown == [
        *(f"turn-{idx:02d}" for idx in range(total - 1)),
        "live last",
        f"turn-{total - 1:02d}",
    ]


async def test_batch_projection_preserves_streaming_row_then_catches_up_in_order(
    tmp_path: Path,
) -> None:
    """A streaming turn keeps its live row unmoved during batch projection; once it ends,
    catch_up_timeline restores all turns in strict record order."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _, second_key = accept_batch(writes, from_user("Second"))
    write_turn(record_path(config), second_key, "Second", at=_at(2))
    lane = LaneRecords(writes, record_time)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = _show_claude_live(
            conn, "live-reply", "live second reply", provider_turn_id="live-second"
        )
    third_id, third_key = accept_batch(writes, from_user("Third"))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        at = _at(4).isoformat()
        record_open_turn(
            conn, OpenTurn("claude_code", SESSION, "streaming-turn", at, at, (third_id,))
        )
        draft = _show_claude_live(
            conn,
            "streaming-draft",
            "streaming",
            provider_turn_id="streaming-turn",
            status=TimelineItemStatus.STREAMING,
        )
    source = ExternalRecordSource("claude_code", config.provider_home, config.workspace)
    [new_turn] = scan_external_record(source, SESSION, (second_key,), now=_at(3)).turns
    old_turn = _failed_harness_turn("old-harness", 0, "old failed")
    profile = RecordProfile("claude_code", config.provider_home, config.workspace)

    commit = await record_observations(
        writes, system_clock(), lambda _a, _h: profile, AGENT, (old_turn, new_turn), ()
    )

    assert commit.gaps == ()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert [row for row in _rows(conn) if row.item_id == "streaming-draft"] == [draft]
        assert unpublished_turns(conn)

    write_turn(record_path(config), third_key, "Third", at=_at(4))
    await lane.end_turn(AGENT, ProviderTurn(SESSION, "streaming-turn"))
    driver = record_driver(writes, config)
    _ = await driver.startup(AGENT)
    assert await driver.catch_up(AGENT, lambda: False)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not unpublished_turns(conn)
        shown = _shown(conn)
    assert shown.index("old failed") < shown.index("Second")
    assert shown.index("Second") < shown.index("live second reply")
    assert shown.index("live second reply") < shown.index("Third")
