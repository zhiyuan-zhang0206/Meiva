from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import admit_record_writer
from agent.runtime.external.harness_foreground import Handed, merge_handed
from agent.runtime.external.harness_inbox import (
    defer_reconciliation,
    reserve_head_batch,
)
from agent.runtime.external.submission import commit_handed, mark_input_group
from base.agents.context import MeivaContext
from base.agents.history.transcript_timeline.sent import RecordInputScope
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.incarnation.write_lease import lock_runtime_writer
from base.agents.messages.harness_input_key import EXTERNAL_ACCEPTED_INPUTS, INPUT_KEY_FIELD
from base.agents.messages.inbound import EXTERNAL_LATE_RECORD_CHECK
from base.agents.runtime_events.boundaries import turn_event
from base.agents.runtime_events.model import TurnAnchor
from base.agents.runtime_events.reader import active_stream, page, turn_state
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.tests.identity_rows import create_agent
from base.db.transaction import async_write_transaction
from base.lm.harness.antigravity.transcript.input_store import ROW_KEY, text_sha256
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session.transcript.record_file import FileRow, UnreadRows
from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.runtime_timeline import (
    active_scope,
    append_batches,
    external_input_pickup_event,
    external_input_turn_id,
    external_timeline_origin,
    timeline_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.effects import stage_refresh
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
    SourceCut,
    pin_cut,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    PreparedSource,
    PreparedTimeline,
    SourceRegistration,
    TimelinePrepare,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import (
    RecordStore,
    StaleSourceError,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import (
    RecordTimeline,
    project_record_rows,
)

_RECORDINGS = (
    Path(__file__).resolve().parents[6] / "tests/fixtures/runtime_timeline/recorded/claude_code"
)
_MACHINE = "claude-pending-order"
_SESSION = "claude-pending-order"
_PRIMARY = "primary-input"
_MERGED = "merged-input"
_BUDGET = ReadBudget(max_bytes=8192, max_rows=32, max_prefix_bytes=8192)


async def test_record_projection_releases_owner_for_inbox_writers_and_rechecks_snapshot(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    agent = _create_external_agent(db_conn)
    other = _create_external_agent(db_conn)
    _ = db_conn.execute(
        "UPDATE agent_harness_epochs SET session_id=%s WHERE agent_id=%s", (_SESSION, agent)
    )
    db_conn.commit()
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    peer = await admit_record_writer(aops_pool, other, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None and peer is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    (inbound,) = _stage_record_inputs(db_conn, agent, record, merged=False)
    [reserved] = await reserve_head_batch(ctx, agent, direct=True)
    assert reserved.id == inbound
    _ = await mark_input_group(ctx, agent, [inbound], _PRIMARY, direct=True)
    assert await defer_reconciliation(
        ctx, agent, [replace(Handed.from_claim(reserved), key=_PRIMARY)]
    ) == [inbound]
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content,status,claimed_at,created_at) "
        "SELECT agent_id,'chat','user',repeat(md5(n::text), 2048),'done',now(),created_at "
        "FROM inbound_messages CROSS JOIN generate_series(1, 64) AS n WHERE id=%s",
        (inbound,),
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content) VALUES "
        "(%s,'compact_request','user','control'),(%s,'chat','user','chat')",
        (other, other),
    )
    db_conn.commit()

    projected, resume = asyncio.Event(), asyncio.Event()
    timeline = RecordTimeline(UserDeliveryMode.PREFIX, UnreadRows())

    async def pause(
        conn: psycopg.AsyncConnection, incarnation: RuntimeIncarnation, source: PreparedSource
    ) -> PreparedTimeline | None:
        write = await timeline(conn, incarnation, source)
        projected.set()
        await resume.wait()
        return write

    worker = await _recovery(aops_pool, ctx, record, prepare_timeline=pause)
    scanner = worker.scanner
    (source,) = await scanner.prepare(owner, _MACHINE)
    aops_pool.timeout = 0.25
    async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:

        async def seal_stale() -> None:
            with pytest.raises(StaleSourceError, match="inbox changed after projection"):
                await scanner.store.seal(owner, source, uuid4(), reduce=_no_effect)

        _ = tasks.create_task(seal_stale())
        await projected.wait()
        try:
            with db_conn.transaction():
                _ = db_conn.execute(
                    "SELECT id FROM agents_meta WHERE id=%s FOR UPDATE NOWAIT", (agent,)
                )
                _ = db_conn.execute(
                    "UPDATE inbound_messages SET content='fresh' WHERE id=%s", (inbound,)
                )
                [command] = await claim_inbound_batch(
                    aops_pool, other, incarnation=peer, deliverable_by_harness=True
                )
                assert command.content == "control"
                [message] = await reserve_head_batch(
                    replace(ctx, original_incarnation=peer), other, direct=True
                )
                assert message.content == "chat"
        finally:
            resume.set()
    assert db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (source.binding.binding_id,),
    ).fetchall() == [(0,)]
    db_conn.commit()
    assert await scanner.store.seal(owner, source, uuid4(), reduce=stage_refresh)
    assert db_conn.execute(
        "SELECT payload ? %s FROM inbound_messages WHERE id=%s",
        (EXTERNAL_LATE_RECORD_CHECK, inbound),
    ).fetchone() == (True,)
    _assert_projected_input(db_conn, agent, inbound)


@pytest.mark.parametrize("sealed_first", [False, True], ids=["ack-first", "seal-first"])
@pytest.mark.parametrize("merged", [False, True], ids=["single", "merged"])
async def test_claude_input_leaves_pending_after_ack_and_record_seal(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    sealed_first: bool,
    merged: bool,
) -> None:
    agent_id = _create_external_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent_id, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    primary, *peers = _stage_record_inputs(db_conn, agent_id, record, merged=merged)
    reserved = await reserve_head_batch(ctx, agent_id, direct=True)
    assert {row.id for row in reserved} == {primary, *peers}
    _ = await mark_input_group(ctx, agent_id, [primary], _PRIMARY, direct=True)
    claims = {row.id: Handed.from_claim(row) for row in reserved}
    handed = [replace(claims[primary], key=_PRIMARY)]
    if peers:
        _ = await mark_input_group(ctx, agent_id, peers, _MERGED, direct=True)
        batch = merge_handed([(claims[row_id], False) for row_id in peers])
        handed.append(replace(batch, key=_MERGED))
        assert set(await defer_reconciliation(ctx, agent_id, handed)) == {primary, *peers}

    recovery = await _recovery(aops_pool, ctx, record)

    async def acknowledge() -> None:
        assert await commit_handed(ctx, agent_id, handed, direct=True) == {primary, *peers}

    if sealed_first:
        await recovery.recover(owner, _MACHINE)
        _assert_projected_input(db_conn, agent_id, primary)
        await acknowledge()
    else:
        await acknowledge()
        assert {row.id for row in list_pending_inbounds(db_conn, agent_id)} == {primary, *peers}
        db_conn.commit()
        await recovery.recover(owner, _MACHINE)
        _assert_projected_input(db_conn, agent_id, primary)

    assert list_pending_inbounds(db_conn, agent_id) == []
    states = db_conn.execute(
        "SELECT status FROM inbound_messages WHERE id=ANY(%s)", ([primary, *peers],)
    ).fetchall()
    assert states == [("done",)] * (1 + len(peers))


async def test_cancelled_record_seal_leaves_cut_and_replays_input_once(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    agent = _create_external_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    (inbound,) = _stage_record_inputs(db_conn, agent, record, merged=False)
    [claim] = await reserve_head_batch(ctx, agent, direct=True)
    assert claim.id == inbound
    _ = await mark_input_group(ctx, agent, [inbound], _PRIMARY, direct=True)
    assert await commit_handed(
        ctx, agent, [replace(Handed.from_claim(claim), key=_PRIMARY)], direct=True
    ) == {inbound}
    worker = await _recovery(aops_pool, ctx, record)
    (source,) = await worker.scanner.prepare(owner, _MACHINE)

    async def expire(
        conn: psycopg.AsyncConnection,
        prepared: PreparedSource,
        fresh: tuple[SourceCandidate, ...],
    ) -> tuple[str, ...]:
        assert fresh
        pending = await stage_refresh(conn, prepared, fresh)
        deadline.reschedule(asyncio.get_running_loop().time())
        _ = await asyncio.Event().wait()
        return pending

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(None) as deadline:
            _ = await worker.scanner.store.seal(owner, source, uuid4(), reduce=expire)

    assert db_conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s",
        (source.binding.binding_id,),
    ).fetchone() == (0,)
    assert db_conn.execute(
        "SELECT count(*) FROM runtime_source_facts WHERE binding_id=%s",
        (source.binding.binding_id,),
    ).fetchone() == (0,)
    db_conn.commit()

    await worker.recover(owner, _MACHINE)
    await worker.recover(owner, _MACHINE)
    _assert_projected_input(db_conn, agent, inbound)
    assert list_pending_inbounds(db_conn, agent) == []


@pytest.mark.parametrize("context_changed", [False, True])
async def test_claude_seal_keeps_one_picked_up_input(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    context_changed: bool,
) -> None:
    agent = _create_external_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    (inbound,) = _stage_record_inputs(db_conn, agent, record, merged=False)
    _ = await reserve_head_batch(ctx, agent, direct=True)
    _ = await mark_input_group(ctx, agent, [inbound], _PRIMARY, direct=True)
    async with async_write_transaction(aops_pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        scope = await active_scope(conn, agent, UserDeliveryMode.PREFIX)
        assert scope is not None
        pickup = external_input_pickup_event(agent, scope, inbound, datetime.now(UTC))
        _ = await append_batches(conn, owner, scope.epoch, scope.context_id, (pickup,), ())
        if context_changed:
            _ = await conn.execute(
                "UPDATE agent_runtime_streams SET context_id=%s WHERE agent_id=%s", (uuid4(), agent)
            )
    recovery = await _recovery(aops_pool, ctx, record)
    await recovery.recover(owner, _MACHINE)
    events = db_conn.execute(
        "SELECT kind,fact_ref FROM agent_runtime_events WHERE agent_id=%s "
        "AND visible AND kind IN ('input','input_ack')",
        (agent,),
    ).fetchall()
    assert events == [("input_ack", inbound)]


async def test_antigravity_sidecar_never_owns_a_canonical_input(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool
) -> None:
    agent = _create_external_agent(db_conn)
    stamp = "2026-12-05T14:10:05Z"
    ids: list[int] = []
    for key in ("older-verified", "newer-verified", "legacy-raw"):
        payload: dict[str, object] = {INPUT_KEY_FIELD: key}
        if key != "legacy-raw":
            payload[EXTERNAL_ACCEPTED_INPUTS] = {key: 0}
        row = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id,kind,source,content,status,created_at,claimed_at,payload) "
            "VALUES (%s,'chat','user','identical','done',%s,%s,%s::jsonb) RETURNING id",
            (agent, stamp, stamp, json.dumps(payload)),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        ids.append(row[0])
    db_conn.commit()
    legacy_marker = f"<!-- meiva-input:{text_sha256('legacy-raw')} -->"
    fields: dict[str, object] = {"type": "USER_INPUT", "status": "DONE", "created_at": stamp}
    raw = (
        FileRow(0, 100, {**fields, "content": "<USER_REQUEST>identical</USER_REQUEST>"}),
        FileRow(
            100,
            200,
            {**fields, "content": "<USER_REQUEST>identical</USER_REQUEST>", ROW_KEY: "legacy-raw"},
        ),
        FileRow(
            200,
            300,
            {**fields, "content": f"<USER_REQUEST>{legacy_marker}\nidentical</USER_REQUEST>"},
        ),
        FileRow(300, 400, {**fields, "type": "PLANNER_RESPONSE", "content": "provider output"}),
    )
    async with aops_pool.connection() as conn:
        result = await project_record_rows(
            conn,
            agent,
            "antigravity",
            raw,
            input_keys={0: "older-verified", 100: "newer-verified", 200: "newer-verified"},
            mode="naive",
            unread=UnreadRows(),
            input_scope=RecordInputScope(0, "antigravity"),
        )
    assert [(row.offset, row.item.inbound_id) for row in result.items if row.item.inbound_id] == [
        (200, ids[2])
    ]
    assert any(item.item.payload == "provider output" for item in result.items)
    assert [key for _, key in result.input_turns] == ["legacy-raw"]


@dataclass(frozen=True)
class _ClaudeTurn:
    key: str
    opening: dict[str, object]
    reply: dict[str, object]
    inbound_id: int


async def _stage_turn(
    conn: psycopg.Connection, ctx: MeivaContext, agent: int, index: int, *, hidden: bool = False
) -> _ClaudeTurn:
    rows = (_RECORDINGS / "record.jsonl").read_bytes().splitlines()
    opening = cast(dict[str, object], json.loads(rows[0]))
    reply = cast(dict[str, object], json.loads(rows[-1]))
    key = f"fixture-turn-{index}"
    stamp = f"2026-12-05T14:2{index}:05Z"
    opening.update(uuid=str(key_uuid(key)), sessionId=_SESSION, timestamp=stamp)
    reply.update(
        uuid=str(uuid4()),
        sessionId=_SESSION,
        timestamp=f"2026-12-05T14:2{index}:08Z",
        parentUuid=opening["uuid"],
    )
    cast(dict[str, object], reply["message"])["id"] = f"fixture-reply-{index}"
    kind = "system_note" if hidden else "chat"
    payload = json.dumps({"note_tag": "lifecycle_restart"}) if hidden else None
    row = conn.execute(
        "INSERT INTO inbound_messages(agent_id,kind,source,content,created_at,payload) "
        "VALUES (%s,%s,'user','fixture input',%s,%s::jsonb) RETURNING id",
        (agent, kind, stamp, payload),
    ).fetchone()
    assert row is not None and isinstance(row[0], int)
    conn.commit()
    reserved = await reserve_head_batch(ctx, agent, direct=True)
    assert row[0] in {item.id for item in reserved}
    _ = await mark_input_group(ctx, agent, [row[0]], key, direct=True)
    return _ClaudeTurn(key, opening, reply, row[0])


def _append_rows(record: Path, *rows: dict[str, object]) -> int:
    offset = record.stat().st_size
    with record.open("a", encoding="utf-8") as stream:
        for row in rows:
            _ = stream.write(json.dumps(row) + "\n")
    return offset


async def _host_boundary(
    pool: AsyncConnectionPool,
    owner: RuntimeIncarnation,
    key: str,
    boundary: Literal["opened", "ended"],
    *,
    at: str,
) -> UUID:
    origin = external_timeline_origin(0, "claude_code", _SESSION)
    turn = external_input_turn_id(origin, 1, key)
    async with async_write_transaction(pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        scope = await active_scope(conn, owner.agent_id, UserDeliveryMode.PREFIX)
        assert scope is not None
        event = turn_event(
            owner.agent_id,
            scope.epoch,
            scope.context_id,
            turn,
            boundary=boundary,
            at=datetime.fromisoformat(at),
            anchor=TurnAnchor(
                origin=origin,
                process_generation=1,
                input_keys=(key,),
                provider_turn_id=None,
                record_start=None,
            )
            if boundary == "opened"
            else None,
        )
        _ = await append_batches(conn, owner, scope.epoch, scope.context_id, (event,), ())
    return turn


@pytest.mark.parametrize("order", ["host-first", "record-first", "never-observed"])
async def test_confirmed_claude_turn_identity_survives_a_late_host_boundary(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path, order: str
) -> None:
    agent = _create_external_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    record.touch()
    recovery = await _recovery(aops_pool, ctx, record)
    first = await _stage_turn(db_conn, ctx, agent, 1)
    _ = await _host_boundary(aops_pool, owner, first.key, "opened", at="2026-12-05T14:21:05Z")
    _ = _append_rows(record, first.opening, first.reply)
    await recovery.recover(owner, _MACHINE)
    _ = await _host_boundary(aops_pool, owner, first.key, "ended", at="2026-12-05T14:21:08Z")

    second = await _stage_turn(db_conn, ctx, agent, 2)
    opening_offset = _append_rows(record, second.opening)
    expected = external_input_turn_id(
        external_timeline_origin(0, "claude_code", _SESSION), 1, second.key
    )
    _ = db_conn.execute("UPDATE agents_meta SET status='running' WHERE id=%s", (agent,))
    db_conn.commit()
    if order == "host-first":
        assert (
            await _host_boundary(aops_pool, owner, second.key, "opened", at="2026-12-05T14:22:06Z")
            == expected
        )
    await recovery.recover(owner, _MACHINE)
    stream = active_stream(db_conn, agent)
    assert stream is not None
    active, _ = turn_state(db_conn, agent, stream)
    assert active == (expected if order == "host-first" else None)
    opening_head = stream.last_seq
    early_page = page(db_conn, agent, stream, first=opening_head, last=opening_head)
    assert [(row.kind, row.turn_id) for row in early_page] == [("input", expected)]
    db_conn.commit()

    if order == "record-first":
        assert (
            await _host_boundary(aops_pool, owner, second.key, "opened", at="2026-12-05T14:22:06Z")
            == expected
        )
    reply_offset = _append_rows(record, second.reply)
    await recovery.recover(owner, _MACHINE)
    _assert_second_turn(
        db_conn,
        agent,
        offsets=(opening_offset, reply_offset),
        opening_head=opening_head,
        expected=expected,
        order=order,
    )


def _assert_second_turn(
    db_conn: psycopg.Connection,
    agent: int,
    *,
    offsets: tuple[int, int],
    opening_head: int,
    expected: UUID,
    order: str,
) -> None:
    rows = cast(
        list[tuple[str, UUID | None, datetime | None, datetime | None]],
        db_conn.execute(
            "SELECT kind,turn_id,started_at,ended_at FROM agent_runtime_events "
            "WHERE agent_id=%s AND start_pos IN (%s,%s) ORDER BY seq",
            (agent, *offsets),
        ).fetchall(),
    )
    assert [(kind, turn) for kind, turn, _, _ in rows] == [
        ("input", expected),
        ("reply", expected),
    ]
    stream = active_stream(db_conn, agent)
    assert stream is not None
    active, opened_at = turn_state(db_conn, agent, stream)
    later_page = page(db_conn, agent, stream, first=opening_head + 1, last=stream.last_seq)
    assert [row.kind for row in later_page] == (
        ["turn_opened", "reply"] if order == "record-first" else ["reply"]
    )
    if order == "never-observed":
        assert (active, opened_at) == (None, None)
        assert rows[1][2:] == (None, None)
    else:
        assert active == expected
        reply_started_at = rows[1][2]
        assert opened_at is not None and reply_started_at is not None
        assert reply_started_at >= opened_at


@pytest.mark.parametrize("split_scan", [False, True])
@pytest.mark.parametrize("timestamped_record", [False, True])
async def test_cold_claude_steer_preserves_record_timing_without_showing_a_duplicate(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    split_scan: bool,
    timestamped_record: bool,
) -> None:
    agent = _create_external_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    record.touch()
    recovery = await _recovery(aops_pool, ctx, record)
    first = await _stage_turn(db_conn, ctx, agent, 1)
    steer = await _stage_turn(db_conn, ctx, agent, 2)
    opened_at = "2026-12-05T14:21:05Z"
    turn = await _host_boundary(aops_pool, owner, first.key, "opened", at=opened_at)
    async with async_write_transaction(aops_pool) as conn:
        _ = await lock_runtime_writer(conn, owner)
        scope = await active_scope(conn, agent, UserDeliveryMode.PREFIX)
        assert scope is not None
        pickup_at = datetime.fromisoformat("2026-12-05T14:21:50Z")
        pickups = tuple(
            external_input_pickup_event(agent, scope, input_.inbound_id, pickup_at)
            for input_ in (first, steer)
        )
        _ = await append_batches(conn, owner, scope.epoch, scope.context_id, pickups, ())
    accepted_at = "2026-12-05T14:22:05Z"
    attachment = _queued_steer(steer, accepted_at)
    if not timestamped_record:
        _ = attachment.pop("timestamp")
    _ = _append_rows(record, first.opening)
    steer_offset = _append_rows(record, attachment)
    if split_scan:
        await recovery.recover(owner, _MACHINE)
    reply_offset = _append_rows(record, steer.reply)
    await recovery.recover(owner, _MACHINE)
    await recovery.recover(owner, _MACHINE)

    rows = db_conn.execute(
        "SELECT kind, turn_id, started_at, visible FROM agent_runtime_events "
        "WHERE agent_id=%s AND start_pos=%s",
        (agent, reply_offset),
    ).fetchall()
    expected_start = datetime.fromisoformat(accepted_at if timestamped_record else opened_at)
    assert rows == [("reply", turn, expected_start, True)]
    timing_rows = db_conn.execute(
        "SELECT visible, started_at FROM agent_runtime_events WHERE agent_id=%s AND start_pos=%s",
        (agent, steer_offset),
    ).fetchall()
    assert timing_rows == ([(False, expected_start)] if timestamped_record else [])
    visible_inputs = db_conn.execute(
        "SELECT kind FROM agent_runtime_events WHERE agent_id=%s AND visible "
        "AND kind IN ('input','input_ack') ORDER BY seq",
        (agent,),
    ).fetchall()
    assert visible_inputs == [("input_ack",), ("input_ack",)]


def _queued_steer(steer: _ClaudeTurn, stamp: str) -> dict[str, object]:
    return {
        "type": "attachment",
        "attachment": {
            "type": "queued_command",
            "source_uuid": steer.opening["uuid"],
            "prompt": "steer",
        },
        "timestamp": stamp,
        "uuid": str(uuid4()),
        "sessionId": _SESSION,
        "isSidechain": False,
    }


async def test_claude_handoff_excludes_a_hidden_legacy_open_and_keeps_new_turns_distinct(
    db_conn: psycopg.Connection, aops_pool: AsyncConnectionPool, tmp_path: Path
) -> None:
    agent = _create_external_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    record.touch()
    legacy = await _stage_turn(db_conn, ctx, agent, 1, hidden=True)
    _ = _append_rows(record, legacy.opening)
    handoff = pin_cut(record, record.stat().st_size, _BUDGET)
    generation = 7
    recovery = await _recovery(aops_pool, ctx, record, handoff=handoff, generation=generation)
    legacy_reply = _append_rows(record, legacy.reply)
    first = await _stage_turn(db_conn, ctx, agent, 2)
    steer = await _stage_turn(db_conn, ctx, agent, 3)
    second = await _stage_turn(db_conn, ctx, agent, 4)
    first_open = _append_rows(record, first.opening)
    steered = _append_rows(record, _queued_steer(steer, "2026-12-05T14:22:07Z"))
    first_reply = _append_rows(record, first.reply)
    second_open = _append_rows(record, second.opening)
    second_reply = _append_rows(record, second.reply)
    await recovery.recover(owner, _MACHINE)
    origin = external_timeline_origin(0, "claude_code", _SESSION)
    first_id = external_input_turn_id(origin, generation, first.key)
    second_id = external_input_turn_id(origin, generation, second.key)
    assert db_conn.execute(
        "SELECT start_pos,kind,turn_id FROM agent_runtime_events WHERE agent_id=%s ORDER BY seq",
        (agent,),
    ).fetchall() == [
        (legacy_reply, "reply", None),
        (first_open, "input", first_id),
        (steered, "input", first_id),
        (first_reply, "reply", first_id),
        (second_open, "input", second_id),
        (second_reply, "reply", second_id),
    ]


def _create_external_agent(
    conn: psycopg.Connection, *, harness: Harness = Harness.CLAUDE_CODE
) -> int:
    agent_id = create_agent(conn)
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness) VALUES (%s,'idling',%s,%s)",
        (agent_id, _MACHINE, harness.value),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,%s,'birth')",
        (agent_id, harness.value),
    )
    _ = conn.execute(
        "INSERT INTO agent_runtime_streams (agent_id,epoch,context_id,active) "
        "VALUES (%s,0,%s,true)",
        (agent_id, uuid4()),
    )
    conn.commit()
    return agent_id


async def _no_effect(
    _conn: psycopg.AsyncConnection,
    _source: PreparedSource,
    _fresh: tuple[SourceCandidate, ...],
) -> tuple[str, ...]:
    return ()


def _stage_record_inputs(
    conn: psycopg.Connection, agent_id: int, record: Path, *, merged: bool
) -> list[int]:
    fixture = "merged-user.jsonl" if merged else "record.jsonl"
    raw = cast(dict[str, object], json.loads((_RECORDINGS / fixture).read_bytes().splitlines()[0]))
    raw["uuid"] = key_uuid(_PRIMARY)
    if merged:
        raw["mergedSendUuids"] = [key_uuid(_MERGED)]
    _ = record.write_text(json.dumps(raw) + "\n")
    stamp = cast(str, raw["timestamp"])
    ids: list[int] = []
    for index in range(3 if merged else 1):
        row = conn.execute(
            "INSERT INTO inbound_messages (agent_id,kind,source,content,created_at) "
            "VALUES (%s,'chat','user',%s,%s) RETURNING id",
            (agent_id, f"test input {index}", stamp),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        ids.append(row[0])
    conn.commit()
    return ids


async def _recovery(
    pool: AsyncConnectionPool,
    ctx: MeivaContext,
    record: Path,
    *,
    handoff: SourceCut = ZERO_CUT,
    generation: int = 1,
    prepare_timeline: TimelinePrepare | None = None,
) -> OwnerRecordRecovery:
    owner = ctx.original_incarnation
    assert owner is not None
    binding = BindingSpec(
        uuid4(), owner.agent_id, 0, _SESSION, "claude_code", _MACHINE, 0, generation
    )
    store = RecordStore(
        pool,
        produce_timeline=prepare_timeline or RecordTimeline(UserDeliveryMode.PREFIX, UnreadRows()),
    )
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                RECORD, f"claude:{_SESSION}", record, _SESSION, ZERO_CUT, ZERO_CUT, handoff
            ),
        ),
        writer_closed=True,
    )
    scanner = RecordRecovery(
        store,
        budget=_BUDGET,
        scan_limit=10,
        check_interval_s=0,
    )
    return OwnerRecordRecovery(scanner, _no_effect, uuid4)


def _assert_projected_input(conn: psycopg.Connection, agent_id: int, inbound_id: int) -> None:
    origin = external_timeline_origin(0, "claude_code", _SESSION)
    block = timeline_id(origin, f"input/{inbound_id}")
    assert conn.execute(
        "SELECT kind FROM agent_runtime_events WHERE agent_id=%s AND block_id=%s", (agent_id, block)
    ).fetchall() == [("input",)]
    conn.commit()
