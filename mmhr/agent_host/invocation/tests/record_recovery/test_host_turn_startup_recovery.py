"""Startup recovery on the delivery loop: record-tail projection and redelivery."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import override
from uuid import UUID, uuid5

import pytest

from base.agents.messages.reply_intent import DISPLAY_TO_USER
from base.clock.tests.fakes import system_clock
from base.host.env.harness.owned_tree import OwnedStop, OwnedTree, OwnedTreeSurvivedError
from base.host.env.process_lifecycle import StopPlan
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.protocol import HarnessSession
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.failure import HarnessStillRunningError
from base.paths import harness_sessions_dir
from mmhr.agent_host.invocation.external.harness_process import HarnessProcessRecord
from mmhr.agent_host.invocation.external.host_projection import (
    ExternalRecordSource,
    read_discovery_key_scope,
    startup_external_scan,
)
from mmhr.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalWrites,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_driver import (
    HostDrivers,
)
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_session import (
    RecordDrain,
)
from mmhr.agent_host.invocation.host_runtime.tests.managed.session_fixture import (
    ScriptedDriver,
    ScriptedSession,
)
from mmhr.agent_host.invocation.host_runtime.tests.managed.stop_fixture import (
    not_rerun,
    undecided,
)
from mmhr.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_chat_view,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnStatus,
    RecordScan,
    TurnObservation,
)
from mmhr.agent_host.invocation.provider.records.record_analysis import (
    RecordAnalysisBatch,
    load_record_analysis,
)
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.settlement.delivery_store import (
    combined_input_key,
    record_delivery_batch,
)
from mmhr.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    read_open_turn,
    record_open_turn,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_projected_sessions,
    read_projected_turn,
    read_projected_turn_for_inbox,
    record_input_keys,
    write_projected_turn,
)
from mmhr.agent_host.invocation.settlement.settled_input import is_settled
from mmhr.agent_host.invocation.tests.record_recovery.claude_record_fixture import (
    SESSION,
    QueuedLane,
    accept_batch,
    from_peer,
    from_user,
    record_config,
    record_driver,
    record_host,
    record_path,
    record_row,
    record_time,
    recover,
    said,
    write_turn,
)
from mmhr.domain.inbox.sqlite_store import read_inbound_facts
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
)
from mmhr.domain.timeline.user_view import write_user_choice
from mmhr.domain.timeline.v4_store import TimelineStoreV4
from mmhr.domain.to_user.delivery.read_state import (
    AdvanceSeen,
    apply_read_state,
)
from mmhr.domain.to_user.delivery.sqlite_store import timeline_head_seq
from mmhr.storage.schemas.agent import AGENT_DB


def _startup_observations(
    writes: HostLocalWrites, config: HostHarnessConfig
) -> Callable[[UUID, tuple[str, ...], RecordAnalysisBatch], RecordScan]:
    source = ExternalRecordSource("claude_code", config.provider_home, config.workspace)

    def startup_observations(
        agent: UUID, keys: tuple[str, ...], analyses: RecordAnalysisBatch
    ) -> RecordScan:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            known = read_projected_sessions(conn, source.harness)
            scoped_keys = read_discovery_key_scope(conn, agent)
        return startup_external_scan(
            source,
            keys,
            known,
            now=record_time(),
            analyses=analyses,
            agent=agent,
            scoped_keys=scoped_keys,
        )

    return startup_observations


async def test_startup_waits_for_the_old_writer_before_settling_an_open_turn(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    inbox_id, key = accept_batch(writes, from_peer("Still running"))
    at = record_time().isoformat()
    open_turn = OpenTurn("claude_code", SESSION, "live", at, at, (inbox_id,))
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_open_turn(conn, open_turn)
        _ = conn.execute(
            "INSERT INTO host_harness_process (singleton, pid, pgid, started_at) VALUES (1, 4242, 4242, 1)"
        )
    write_turn(record_path(config), key, "Still running", closed=False)
    driver = record_driver(writes, config)
    writer_running = True

    def stop_tree(tree: OwnedTree, _: StopPlan) -> OwnedStop:
        assert tree == OwnedTree(4242, 4242, 1)
        if writer_running:
            raise OwnedTreeSurvivedError(tree.pid, (tree.pid,))
        return OwnedStop.ABSENT

    driver.processes = HarnessProcessRecord(writes, stop_tree=stop_tree)
    with pytest.raises(HarnessStillRunningError):
        _ = await driver.startup(AGENT)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_open_turn(conn) == open_turn
        assert read_projected_turn_for_inbox(conn, inbox_id) is None

    writer_running = False
    assert await driver.startup(AGENT) == frozenset()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        turn = read_projected_turn_for_inbox(conn, inbox_id)
        assert turn is not None and turn.status is ProjectedTurnStatus.INTERRUPTED


async def test_startup_projects_a_closed_delivered_turn_and_does_not_redeliver(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    wake = QueuedLane()
    writes = record_host(home, wake)
    config = record_config(home)
    inbox_id = writes.accept(from_peer("Completed before the host crashed")).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key(AGENT, [inbox_id])
        record_delivery_batch(
            conn, key, [inbox_id], agent=AGENT, created_at=record_time().isoformat()
        )
    write_turn(record_path(config), key, "Completed before the host crashed")

    # Recover after a new host starts: no running worker yet.
    await recover(writes, config)
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None and turn.status is ProjectedTurnStatus.COMPLETED
    assert turn.result.session_id == SESSION
    assert turn.reply_item_id is not None
    await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_projected_turn_for_inbox(conn, inbox_id) == turn
        assert conn.execute(
            "SELECT COUNT(*) FROM timeline_items WHERE kind = 'assistant_message' AND source_key IS NOT NULL"
        ).fetchone() == (1,)


async def test_startup_projects_consumed_open_input_as_interrupted(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    wake = QueuedLane()
    writes = record_host(home, wake)
    config = record_config(home)
    inbox_id = writes.accept(from_peer("Crashed mid-turn")).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key(AGENT, [inbox_id])
        record_delivery_batch(
            conn, key, [inbox_id], agent=AGENT, created_at=record_time().isoformat()
        )
    write_turn(record_path(config), key, "Crashed mid-turn", closed=False)

    await recover(writes, config)
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        turn = read_projected_turn_for_inbox(conn, inbox_id)
    assert turn is not None
    assert turn.status is ProjectedTurnStatus.INTERRUPTED
    assert turn.reply_item_id is None


@pytest.mark.parametrize("completed", [False, True])
async def test_the_next_host_reads_the_real_record_of_a_killed_turn(
    tmp_path: Path, completed: bool
) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    config = record_config(home)
    inbox_id = writes.accept(from_peer("Killed mid-turn")).receipt.inbox_id
    at = record_time().isoformat()
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key(AGENT, [inbox_id])
        record_delivery_batch(conn, key, [inbox_id], agent=AGENT, created_at=at)
        record_open_turn(conn, OpenTurn("claude_code", None, "live", at, at, (inbox_id,)))
    write_turn(record_path(config), key, "Killed mid-turn", closed=completed)

    await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_open_turn(conn) is None
        later = read_inbound_facts(conn, AGENT, after_id=inbox_id, limit=8)
    notes = [fact.content for fact in later]
    assert len(notes) == (0 if completed else 1)
    assert all(f"inbox #{inbox_id}" in note for note in notes)


def _deliver(
    writes: HostLocalWrites, config: HostHarnessConfig, *batches: tuple[str, ...]
) -> list[tuple[int, ...]]:
    """Accept each batch's messages, record its delivery batch and write its closed record turn."""
    delivered: list[tuple[int, ...]] = []
    for texts in batches:
        inbox_ids = tuple(writes.accept(from_peer(text)).receipt.inbox_id for text in texts)
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            key = combined_input_key(AGENT, inbox_ids)
            record_delivery_batch(
                conn, key, inbox_ids, agent=AGENT, created_at=record_time().isoformat()
            )
        write_turn(record_path(config), key, " / ".join(texts))
        delivered.append(inbox_ids)
    return delivered


@pytest.mark.parametrize("bound", [SESSION, "00000000-0000-4000-b000-00000000f029", None])
async def test_older_or_missing_records_cannot_clear_an_unresolved_offer(
    tmp_path: Path, bound: str | None
) -> None:
    """Only a readable record for the offer can establish absence."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _ = _deliver(writes, config, ("Answered in the first session",))
    await recover(writes, config)
    # A directory in its place fails to read for every user, root included.
    record_path(config).unlink()
    record_path(config).mkdir()
    at = record_time().isoformat()
    if bound is not None:
        FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent)).save(
            SessionRecord(AGENT.int, bound, str(config.workspace), "", at, at, "claude_code")
        )
    inbox_id = writes.accept(from_peer("Handed over, never read")).receipt.inbox_id
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        key = combined_input_key(AGENT, [inbox_id])
        record_delivery_batch(conn, key, [inbox_id], agent=AGENT, created_at=at)
    waiting = await recover(writes, config)
    assert waiting == frozenset({inbox_id})
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert not is_settled(conn, inbox_id)


class _RecordReadingDriver(ScriptedDriver):
    """Scripted sessions, and the real reading of the record before each of them."""

    def __init__(self, reader: HostDrivers) -> None:
        super().__init__(ScriptedSession())
        self.reader = reader
        self.offered: list[tuple[int, ...]] = []

    @override
    async def startup(self, agent: UUID) -> frozenset[int]:
        return await self.reader.startup(agent)

    @override
    async def catch_up(self, agent: UUID, publishing: Callable[[], bool]) -> bool:
        return await self.reader.catch_up(agent, publishing)

    @override
    async def decide(self, agent: UUID, undecided: frozenset[int]) -> RecordDrain:
        return await self.reader.decide(agent, undecided)

    @override
    async def open_session(self, agent: UUID, first: HarnessTurn | None) -> HarnessSession:
        assert first is not None
        self.session = ScriptedSession()
        self.offered.append(tuple(fact.receipt.inbox_id for fact in first.members))
        return self.session


def _seed_recovery_record(record: Path, found: str) -> None:
    match found:
        case "partial tail" | "invalid row":
            write_turn(record, "earlier input", "Earlier")
            with record.open("ab") as stream:
                _ = stream.write(b'{"type":"user"' + (b"\n" if found == "invalid row" else b""))
        case "absent" | "answered" | "never readable":
            record.mkdir(parents=True)
        case "new binding":
            write_turn(record, "newer input", "The replacement session has a readable record")
        case "missing":
            pass
        case _:
            raise ValueError(f"Unknown record fixture {found}")


@pytest.mark.parametrize(
    "found",
    [
        "absent",
        "answered",
        "never readable",
        "missing",
        "partial tail",
        "invalid row",
        "new binding",
    ],
)
async def test_an_input_waits_until_the_record_can_be_read(tmp_path: Path, found: str) -> None:
    """A record that cannot be read tells nothing of the last input. A newer one does not wait."""
    home = tmp_path.resolve()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    record = record_path(config)
    _seed_recovery_record(record, found)
    at = record_time().isoformat()
    opened = (record_time() + timedelta(seconds=1)).isoformat() if found == "new binding" else at
    FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent)).save(
        SessionRecord(AGENT.int, SESSION, str(config.workspace), "", opened, opened, "claude_code")
    )
    last = writes.accept(from_peer("Handed over before the stop")).receipt.inbox_id
    key = combined_input_key(AGENT, [last])
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        record_delivery_batch(conn, key, [last], agent=AGENT, created_at=at)
    driver = _RecordReadingDriver(record_driver(writes, config))
    service = DeliveryService(writes, system_clock(), driver, mint_selection=lambda: "selection")
    wake, stop = asyncio.Event(), asyncio.Event()
    worker = asyncio.create_task(service.run_inbox(AGENT, wake, stop))
    async with asyncio.timeout(10):
        while not undecided(writes):
            await asyncio.sleep(0.01)
        [waits] = undecided(writes)
        assert f"inbox #{last}: Handed over before the stop" in waits
        assert driver.offered == []
        if found in ("absent", "answered"):
            record.rmdir()
            write_turn(record, "another input", "Earlier")
        if found == "answered":
            write_turn(record, key, "Handed over before the stop")
        newer = writes.accept(from_peer("Newer")).receipt.inbox_id
        wake.set()
        while newer not in service.running_inputs(AGENT):
            await asyncio.sleep(0.01)
        first = (last, newer) if found == "absent" else (newer,)
        assert driver.offered == [first]
        stop.set()
        wake.set()
        await worker
    assert [item for batch in driver.offered for item in batch].count(last) == (found == "absent")
    assert undecided(writes) == [waits] and not_rerun(writes) == []
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert is_settled(conn, last) is (found == "answered")


def _observe(writes: HostLocalWrites, config: HostHarnessConfig) -> tuple[TurnObservation, ...]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        keys = record_input_keys(conn)
    scan = _startup_observations(writes, config)(
        AGENT, keys, RecordAnalysisBatch(load_record_analysis)
    )
    assert not scan.gaps
    return scan.turns


def _seed_canonical(
    writes: HostLocalWrites, observation: TurnObservation, inbox_ids: tuple[int, ...]
) -> None:
    """Project a closed turn the way an earlier live projection batched its inputs."""
    turn = ProjectedTurn(
        observation.turn_key,
        observation.status,
        observation.result,
        started_at=observation.started_at,
        ended_at=observation.ended_at,
        origin=observation.origin,
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projected_turn(conn, turn, inbox_ids=inbox_ids)


def _gap_details(writes: HostLocalWrites) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows: list[tuple[str]] = conn.execute(
            "SELECT payload FROM timeline_items WHERE source = 'projection_gap'"
        ).fetchall()
    return [detail for (detail,) in rows]


async def test_startup_replays_a_reply_at_its_record_time(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    config = record_config(home)
    _ = _deliver(writes, config, ("Answered last week",))

    await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        created: list[tuple[str]] = conn.execute(
            "SELECT created_at FROM timeline_items "
            "WHERE kind = 'assistant_message' AND source_key IS NOT NULL"
        ).fetchall()
    assert [datetime.fromisoformat(at) for (at,) in created] == [record_time()]


def _mark_seen(writes: HostLocalWrites, item: str | None = None) -> None:
    """The user has read up to the row with the text `item`, or everything."""
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        rows = TimelineStoreV4().read_page(conn, limit=20).items
        seq = max(int(row.seq) for row in rows if item in (None, row.payload))
        apply_read_state(conn, AdvanceSeen(seq), timeline_head_seq=timeline_head_seq)


async def _read_late(writes: HostLocalWrites, config: HostHarnessConfig, marker: str) -> None:
    """Read the turn "Skipped" after "Later", whose messages the caller has marked as seen or not.

    An upgrade can teach the reader a turn that an older Host skipped."""
    record = record_path(config)
    known = record.read_text(encoding="utf-8")
    record.unlink()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        first = read_inbound_facts(conn, AGENT, after_id=0, limit=1)[0].receipt.inbox_id
    write_turn(record, combined_input_key(AGENT, [first]), "Skipped", marker=marker)
    with record.open("a", encoding="utf-8") as stream:
        _ = stream.write(known)
    await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_projected_turn_for_inbox(conn, first) is not None


async def _later_turn_read(home: Path) -> tuple[HostLocalWrites, HostHarnessConfig]:
    writes, config = record_host(home, QueuedLane()), record_config(home)
    _ = accept_batch(writes, from_user("Skipped"))
    _, later = accept_batch(writes, from_user("Later"))
    write_turn(record_path(config), later, "Later", at=record_time() + timedelta(minutes=5))
    await recover(writes, config)
    return writes, config


@pytest.mark.parametrize("marker", [f"{DISPLAY_TO_USER}\n", ""])
async def test_a_turn_read_after_a_later_one_is_history(tmp_path: Path, marker: str) -> None:
    writes, config = await _later_turn_read(tmp_path.resolve())
    _mark_seen(writes)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        write_user_choice(conn, shown=False)

    await _read_late(writes, config, marker)

    assert said(writes) == ["Skipped", "Skipped reply", "Later", "Later reply"]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        view = read_chat_view(conn, born_displayed=True)
        inbox = read_inbound_facts(conn, AGENT, after_id=0, limit=8)
        _, revision = TimelineStoreV4().head_cursor(conn)
    assert (view.unread, view.hidden) == (False, True)
    # Nor is the Agent asked to say an old reply again.
    assert [fact.content for fact in inbox] == ["Skipped", "Later"]
    await recover(writes, config)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert TimelineStoreV4().head_cursor(conn)[1] == revision


async def test_a_turn_read_late_leaves_an_unread_reply_unread(tmp_path: Path) -> None:
    writes, config = await _later_turn_read(tmp_path.resolve())
    _mark_seen(writes, "Later")
    assert said(writes, unread=True) == ["Later reply"]

    await _read_late(writes, config, f"{DISPLAY_TO_USER}\n")

    assert said(writes, unread=True) == ["Later reply"]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_chat_view(conn, born_displayed=True).unread


async def test_a_reply_after_a_turn_read_late_is_unread(tmp_path: Path) -> None:
    writes, config = await _later_turn_read(tmp_path.resolve())
    _mark_seen(writes)
    await _read_late(writes, config, f"{DISPLAY_TO_USER}\n")
    _, key = accept_batch(writes, from_user("New"))
    _mark_seen(writes)

    write_turn(record_path(config), key, "New", at=record_time() + timedelta(minutes=9))
    await recover(writes, config)

    assert said(writes, unread=True) == ["New reply"]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_chat_view(conn, born_displayed=True).unread


def _write_interrupted(path: Path, input_key: str, text: str, at: datetime) -> None:
    write_turn(path, input_key, text, closed=False, at=at)
    input_id = key_uuid(input_key)
    stop = record_row(
        "user",
        str(uuid5(UUID(input_id), "stop")),
        input_id,
        [{"type": "text", "text": "[Request interrupted by user]"}],
        message_id="",
        at=at + timedelta(seconds=1),
    )
    with path.open("a", encoding="utf-8") as stream:
        _ = stream.write(json.dumps(stop) + "\n")


@dataclass(frozen=True)
class _Session:
    """A session whose first turns were interrupted, and then `later` completed ones."""

    writes: HostLocalWrites
    config: HostHarnessConfig
    interrupted: tuple[str, ...]
    later: tuple[str, ...]

    def record(self, *, skip: int | None = None, moved: int | None = None) -> None:
        """Write the record, without the interrupted turn `skip`, or with another end of `moved`."""
        path = record_path(self.config)
        path.unlink(missing_ok=True)
        for number, key in enumerate(self.interrupted):
            if number != skip:
                at = record_time() + timedelta(minutes=number, seconds=5 if number == moved else 0)
                _write_interrupted(path, key, f"Stopped {number}", at)
        for number, key in enumerate(self.later):
            at = record_time() + timedelta(hours=1, minutes=number)
            write_turn(path, key, f"Later {number} {'x' * 2000}", at=at)

    async def read(self) -> tuple[int, int]:
        """Read the record: how many rows and how many bytes that wrote."""
        database = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        log = database.with_name("agent.db-wal")
        # Close pooled idle handles so the WAL starts fresh instead of reusing frames from an
        # earlier write; while this read snapshot stays open, the WAL only grows.
        self.writes.close()
        with AGENT_DB.read(database, timeout_s=2) as conn:
            _, revision = TimelineStoreV4().head_cursor(conn)
            size = log.stat().st_size if log.exists() else 0
            _ = await record_driver(self.writes, self.config).decide(AGENT, frozenset())
            written = (log.stat().st_size if log.exists() else 0) - size
        return self.head()[1] - revision, written

    def head(self) -> tuple[int, int]:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return TimelineStoreV4().head_cursor(conn)

    def rows(self) -> int:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return len(TimelineStoreV4().read_page(conn, limit=200).items)


def _session(home: Path, *, interrupted: int, later: int) -> _Session:
    home.mkdir()
    writes, config = record_host(home, QueuedLane()), record_config(home)
    stopped = [accept_batch(writes, from_user(f"Stopped {n}"))[1] for n in range(interrupted)]
    after = [accept_batch(writes, from_user(f"Later {n}"))[1] for n in range(later)]
    return _Session(writes, config, tuple(stopped), tuple(after))


async def test_an_unchanged_record_writes_nothing(tmp_path: Path) -> None:
    session = _session(tmp_path.resolve() / "home", interrupted=4, later=10)
    session.record()
    assert (await session.read())[0] > 0

    assert await session.read() == (0, 0)


async def test_reading_a_longer_record_opens_no_more_databases(tmp_path: Path) -> None:
    opened: list[str] = []
    listening = True

    def on_event(event: str, _: tuple[object, ...]) -> None:
        if listening and event == "sqlite3.connect":
            opened.append(event)

    async def read_again(later: int) -> int:
        session = _session(tmp_path.resolve() / str(later), interrupted=4, later=later)
        session.record()
        _ = await session.read()
        opened.clear()
        _ = await session.read()
        return len(opened)

    sys.addaudithook(on_event)
    try:
        assert 0 < await read_again(40) == await read_again(5)
    finally:
        listening = False  # An audit hook cannot be removed.


async def test_a_new_turn_writes_no_more_in_a_long_session_than_in_a_short_one(
    tmp_path: Path,
) -> None:
    async def next_turn(later: int) -> tuple[int, int]:
        session = _session(tmp_path.resolve() / str(later), interrupted=4, later=later)
        session.record()
        _ = await session.read()
        _, key = accept_batch(session.writes, from_user("New"))
        write_turn(record_path(session.config), key, "New", at=record_time() + timedelta(hours=9))
        written = await session.read()
        assert said(session.writes)[-1] == "New reply"
        return written

    short_rows, short_bytes = await next_turn(60)
    long_rows, long_bytes = await next_turn(240)

    assert 0 < long_rows == short_rows
    assert 0 < long_bytes < 1.5 * short_bytes


@pytest.mark.parametrize("change", ["added", "changed"])
async def test_one_old_interrupted_turn_moves_the_later_rows_once(
    tmp_path: Path, change: str
) -> None:
    session = _session(tmp_path.resolve() / "home", interrupted=4, later=10)
    session.record(skip=1 if change == "added" else None)
    _ = await session.read()

    session.record(moved=1 if change == "changed" else None)
    rows, _ = await session.read()

    # Each row once, and the few of the turn itself.
    assert 0 < rows <= session.rows() + 4
    assert await session.read() == (0, 0)


async def test_startup_keeps_a_batch_with_its_canonical_turn_when_the_record_splits_it(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    config = record_config(home)
    (first,), (steered,) = _deliver(writes, config, ("Start the task",), ("Steer it",))
    observed = _observe(writes, config)
    assert len(observed) == 2
    canonical, split = observed
    # The live projection absorbed the steered input into the running turn.
    _seed_canonical(writes, canonical, (first, steered))

    await recover(writes, config)
    assert _gap_details(writes) == []
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        owner = read_projected_turn_for_inbox(conn, steered)
        assert owner is not None and owner.turn_key == canonical.turn_key
        assert read_projected_turn(conn, split.turn_key) is None


async def test_startup_records_gaps_for_inputs_no_canonical_turn_accounts_for(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = record_host(home, QueuedLane())
    config = record_config(home)
    (first,), (steered, unclaimed) = _deliver(
        writes, config, ("Start the task",), ("Steer it", "Unclaimed follow-up")
    )
    canonical, split = _observe(writes, config)
    # The canonical turn claims an input its record turn never named and misses its own.
    _seed_canonical(writes, canonical, (steered,))

    await recover(writes, config)
    details = _gap_details(writes)
    assert all(text.startswith("Part of the claude_code record could not be") for text in details)
    assert sorted(text.partition("Reason: ")[2] for text in details) == [
        "An inbox input cannot belong to two projected turns",
        "Closed record contradicts its canonical turn projection",
    ]
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_projected_turn(conn, split.turn_key) is None
        assert read_projected_turn_for_inbox(conn, first) is None
        assert read_projected_turn_for_inbox(conn, unclaimed) is None
