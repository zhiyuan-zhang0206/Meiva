from __future__ import annotations

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.rows import DictRow

from base.agents.history.runtime_locators import NativeBodyBatch, source_key
from base.agents.history.timeline_item import ResolvedTimelineBody, TimelineItem
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import key_bytes
from base.api_contracts.runtime_event import RuntimeBodyState, format_utc_ms
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import create_agent
from scripts.data_plane_ops.backfill_runtime_event_times import backfill_all


def _seed_agent_stream(
    conn: psycopg.Connection,
    *,
    harness: str,
    machine: str,
    epoch_started_at: datetime,
    last_seq: int,
) -> tuple[int, UUID]:
    agent = create_agent(conn)
    ctx = uuid4()
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta(id, status, machine, harness) VALUES (%s, 'idling', %s, %s)",
            (agent, machine, harness),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id, seq, harness, switched_by, started_at) "
            "VALUES (%s, 0, %s, 'birth', %s)",
            (agent, harness, epoch_started_at),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id, epoch, context_id, active, last_seq) "
            "VALUES (%s, 0, %s, true, %s)",
            (agent, ctx, last_seq),
        )
    return agent, ctx


def _insert_event(
    conn: psycopg.Connection,
    *,
    agent: int,
    seq: int,
    ctx: UUID,
    kind: str,
    started_at: datetime | None,
    ended_at: datetime | None,
    turn_id: UUID | None = None,
    block_id: UUID | None = None,
    checkpoint_id: str | None = None,
    binding_id: UUID | None = None,
    start_pos: int | None = None,
    end_pos: int | None = None,
    block_pos: int | None = None,
) -> str:
    skey = source_key(agent, "backfill-test", f"seq-{seq}", kind)
    with conn.transaction():
        if started_at is None or ended_at is None:
            _ = conn.execute(
                "ALTER TABLE public.agent_runtime_events "
                "DROP CONSTRAINT IF EXISTS agent_runtime_events_time_order_check"
            )
        _ = conn.execute(
            """
            INSERT INTO agent_runtime_events(
                agent_id, seq, epoch, context_id, kind, source_key, semantic_digest,
                turn_id, block_id, provenance, visible, quote_eligible,
                started_at, ended_at, checkpoint_id, binding_id,
                start_pos, end_pos, block_pos, anchor_digest
            ) VALUES (
                %s, %s, 0, %s, %s, %s, %s,
                %s, %s, 'provider', %s, false,
                %s, %s, %s, %s,
                %s, %s, %s, %s
            )
            """,
            (
                agent,
                seq,
                ctx,
                kind,
                key_bytes(skey),
                sha256(skey.encode()).digest(),
                turn_id,
                block_id,
                kind not in ("turn_opened", "turn_ended", "context_membership"),
                started_at,
                ended_at,
                checkpoint_id,
                binding_id,
                start_pos,
                end_pos,
                block_pos,
                sha256(b"anchor").digest() if (checkpoint_id or binding_id) else None,
            ),
        )
        if started_at is None or ended_at is None:
            _ = conn.execute(
                "ALTER TABLE public.agent_runtime_events "
                "ADD CONSTRAINT agent_runtime_events_time_order_check "
                "CHECK (started_at IS NOT NULL AND ended_at IS NOT NULL AND ended_at >= started_at) "
                "NOT VALID"
            )
    return skey


def _fetch_times(
    conn: psycopg.Connection, agent: int
) -> dict[int, tuple[datetime | None, datetime | None]]:
    rows = conn.execute(
        "SELECT seq, started_at, ended_at FROM agent_runtime_events "
        "WHERE agent_id = %s ORDER BY seq",
        (agent,),
    ).fetchall()
    return {
        int(seq): (
            s.astimezone(UTC) if isinstance(s, datetime) else None,
            e.astimezone(UTC) if isinstance(e, datetime) else None,
        )
        for seq, s, e in rows
    }


def _seed_native_fixture(
    db_conn: psycopg.Connection, epoch_ts: datetime, t0: datetime
) -> tuple[int, dict[int, tuple[str, TimelineItem]], datetime, datetime]:
    native_agent, native_ctx = _seed_agent_stream(
        db_conn, harness="meiva", machine="ubuntu", epoch_started_at=epoch_ts, last_seq=10
    )
    turn_old, tc_block = uuid4(), uuid4()
    _ = _insert_event(
        db_conn,
        agent=native_agent,
        seq=1,
        ctx=native_ctx,
        kind="turn_opened",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
    )
    key_input = _insert_event(
        db_conn,
        agent=native_agent,
        seq=2,
        ctx=native_ctx,
        kind="input",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
        checkpoint_id="ckpt-1",
        start_pos=0,
        end_pos=4,
        block_pos=0,
    )
    key_reason = _insert_event(
        db_conn,
        agent=native_agent,
        seq=3,
        ctx=native_ctx,
        kind="reasoning",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
        checkpoint_id="ckpt-1",
        start_pos=1,
        end_pos=4,
        block_pos=0,
    )
    key_call = _insert_event(
        db_conn,
        agent=native_agent,
        seq=4,
        ctx=native_ctx,
        kind="tool_call",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
        block_id=tc_block,
        checkpoint_id="ckpt-1",
        start_pos=1,
        end_pos=4,
        block_pos=1,
    )
    key_res = _insert_event(
        db_conn,
        agent=native_agent,
        seq=5,
        ctx=native_ctx,
        kind="tool_result",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
        block_id=tc_block,
        checkpoint_id="ckpt-1",
        start_pos=2,
        end_pos=4,
        block_pos=0,
    )
    key_reply = _insert_event(
        db_conn,
        agent=native_agent,
        seq=6,
        ctx=native_ctx,
        kind="reply",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
        checkpoint_id="ckpt-1",
        start_pos=3,
        end_pos=4,
        block_pos=0,
    )
    _ = _insert_event(
        db_conn,
        agent=native_agent,
        seq=7,
        ctx=native_ctx,
        kind="turn_ended",
        started_at=None,
        ended_at=None,
        turn_id=turn_old,
    )
    turn_new = uuid4()
    new_start = t0 + timedelta(hours=1)
    new_end = new_start + timedelta(seconds=12)
    _ = _insert_event(
        db_conn,
        agent=native_agent,
        seq=8,
        ctx=native_ctx,
        kind="turn_opened",
        started_at=new_start,
        ended_at=new_start,
        turn_id=turn_new,
    )
    _ = _insert_event(
        db_conn,
        agent=native_agent,
        seq=9,
        ctx=native_ctx,
        kind="reply",
        started_at=new_start,
        ended_at=new_end,
        turn_id=turn_new,
        checkpoint_id="ckpt-2",
        start_pos=0,
        end_pos=1,
        block_pos=0,
    )
    _ = _insert_event(
        db_conn,
        agent=native_agent,
        seq=10,
        ctx=native_ctx,
        kind="turn_ended",
        started_at=new_end,
        ended_at=new_end,
        turn_id=turn_new,
    )
    native_items: dict[int, tuple[str, TimelineItem]] = {
        2: (
            key_input,
            TimelineItem(
                item_id="0.0", kind="inbound_chat", payload="run ls", created_at=format_utc_ms(t0)
            ),
        ),
        3: (
            key_reason,
            TimelineItem(
                item_id="1.0",
                kind="agent_reasoning",
                payload="thinking...",
                created_at=format_utc_ms(t0 + timedelta(seconds=10)),
                reasoning_ms=6000,
            ),
        ),
        4: (
            key_call,
            TimelineItem(
                item_id="1.1",
                kind="agent_code",
                payload="ls",
                created_at=format_utc_ms(t0 + timedelta(seconds=10)),
            ),
        ),
        5: (
            key_res,
            TimelineItem(
                item_id="2.0",
                kind="code_output",
                payload="ok",
                created_at=format_utc_ms(t0 + timedelta(seconds=14)),
            ),
        ),
        6: (
            key_reply,
            TimelineItem(
                item_id="3.0",
                kind="agent_chat",
                payload="done",
                created_at=format_utc_ms(t0 + timedelta(seconds=18)),
            ),
        ),
    }
    return native_agent, native_items, new_start, new_end


def _seed_external_fixtures(
    db_conn: psycopg.Connection, epoch_ts: datetime
) -> tuple[int, str, str, int]:
    ext_online, ext_online_ctx = _seed_agent_stream(
        db_conn, harness="codex", machine="macmini", epoch_started_at=epoch_ts, last_seq=4
    )
    binding_online = uuid4()
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings(binding_id,agent_id,epoch,session_id,harness,"
            "machine,placement_revision,process_generation,state) "
            "VALUES (%s,%s,0,'sess-1','codex','macmini',0,1,'active')",
            (binding_online, ext_online),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_source_watermarks(binding_id,source_kind,source_identity,locator,"
            "record_revision,epoch_start,legacy_settled_cut,handoff_end,start_anchor_digest,"
            "handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id) "
            "VALUES (%s,'record','sess-1','/tmp/sess-1.jsonl','rev1',0,0,0,%s,%s,20,2,%s,%s)",
            (binding_online, "0" * 64, "0" * 64, "a" * 64, uuid4()),
        )
    ext_turn = uuid4()
    _ = _insert_event(
        db_conn,
        agent=ext_online,
        seq=1,
        ctx=ext_online_ctx,
        kind="turn_opened",
        started_at=None,
        ended_at=None,
        turn_id=ext_turn,
    )
    ext_in_key = _insert_event(
        db_conn,
        agent=ext_online,
        seq=2,
        ctx=ext_online_ctx,
        kind="input",
        started_at=None,
        ended_at=None,
        turn_id=ext_turn,
        binding_id=binding_online,
        start_pos=0,
        end_pos=10,
        block_pos=0,
    )
    ext_rep_key = _insert_event(
        db_conn,
        agent=ext_online,
        seq=3,
        ctx=ext_online_ctx,
        kind="reply",
        started_at=None,
        ended_at=None,
        turn_id=ext_turn,
        binding_id=binding_online,
        start_pos=10,
        end_pos=20,
        block_pos=0,
    )
    _ = _insert_event(
        db_conn,
        agent=ext_online,
        seq=4,
        ctx=ext_online_ctx,
        kind="turn_ended",
        started_at=None,
        ended_at=None,
        turn_id=ext_turn,
    )
    ext_offline, ext_offline_ctx = _seed_agent_stream(
        db_conn, harness="claude_code", machine="macbook-air", epoch_started_at=epoch_ts, last_seq=2
    )
    binding_offline = uuid4()
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings(binding_id,agent_id,epoch,session_id,harness,"
            "machine,placement_revision,process_generation,state) "
            "VALUES (%s,%s,0,'sess-off','claude_code','macbook-air',0,1,'active')",
            (binding_offline, ext_offline),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_source_watermarks(binding_id,source_kind,source_identity,locator,"
            "record_revision,epoch_start,legacy_settled_cut,handoff_end,start_anchor_digest,"
            "handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id) "
            "VALUES (%s,'record','sess-off','/tmp/sess-off.jsonl','rev1',0,0,0,%s,%s,10,1,%s,%s)",
            (binding_offline, "0" * 64, "0" * 64, "b" * 64, uuid4()),
        )
    off_turn = uuid4()
    _ = _insert_event(
        db_conn,
        agent=ext_offline,
        seq=1,
        ctx=ext_offline_ctx,
        kind="turn_opened",
        started_at=None,
        ended_at=None,
        turn_id=off_turn,
    )
    _ = _insert_event(
        db_conn,
        agent=ext_offline,
        seq=2,
        ctx=ext_offline_ctx,
        kind="reply",
        started_at=None,
        ended_at=None,
        turn_id=off_turn,
        binding_id=binding_offline,
        start_pos=0,
        end_pos=10,
        block_pos=0,
    )
    return ext_online, ext_in_key, ext_rep_key, ext_offline


def _make_fake_native_reader(
    native_items: dict[int, tuple[str, TimelineItem]],
):
    def fake_native_reader(
        _conn: psycopg.Connection[DictRow], batch: NativeBodyBatch
    ) -> tuple[ResolvedTimelineBody, ...]:
        return tuple(
            ResolvedTimelineBody(
                seq=loc.seq,
                source_key=native_items[int(loc.seq)][0],
                body_state=RuntimeBodyState.AVAILABLE,
                item=native_items[int(loc.seq)][1],
            )
            for loc in batch.locators
        )

    return fake_native_reader


def _make_fake_external_fetcher(ext_in_key: str, ext_rep_key: str, t0: datetime):
    async def fake_external_fetcher(
        binding: reader.RecordBinding,
        rows: list[reader.EventRow],
        _mode: UserDeliveryMode,
    ) -> dict[int, ResolvedTimelineBody]:
        if binding.machine == "macbook-air":
            return {
                row.seq: ResolvedTimelineBody(
                    seq=str(row.seq),
                    source_key=row.event().source_key,
                    body_state=RuntimeBodyState.OFFLINE,
                )
                for row in rows
            }
        ext_map = {
            2: (
                ext_in_key,
                TimelineItem(
                    item_id="h0.0",
                    kind="inbound_chat",
                    payload="hi",
                    created_at=format_utc_ms(t0 + timedelta(seconds=1)),
                ),
            ),
            3: (
                ext_rep_key,
                TimelineItem(
                    item_id="h10.0",
                    kind="agent_chat",
                    payload="hello",
                    created_at=format_utc_ms(t0 + timedelta(seconds=5)),
                ),
            ),
        }
        return {
            row.seq: ResolvedTimelineBody(
                seq=str(row.seq),
                source_key=ext_map[row.seq][0],
                body_state=RuntimeBodyState.AVAILABLE,
                item=ext_map[row.seq][1],
            )
            for row in rows
        }

    return fake_external_fetcher


def _assert_backfilled_times(
    db_conn: psycopg.Connection,
    *,
    native_agent: int,
    ext_online: int,
    ext_offline: int,
    epoch_ts: datetime,
    t0: datetime,
    new_start: datetime,
    new_end: datetime,
) -> None:
    native_times = _fetch_times(db_conn, native_agent)
    assert {seq: native_times[seq] for seq in (1, 2, 3, 4, 5, 6, 7, 9)} == {
        1: (t0, t0),
        2: (t0, t0),
        3: (t0, t0 + timedelta(seconds=6)),
        4: (t0 + timedelta(seconds=6), t0 + timedelta(seconds=10)),
        5: (t0 + timedelta(seconds=10), t0 + timedelta(seconds=14)),
        6: (t0 + timedelta(seconds=14), t0 + timedelta(seconds=18)),
        7: (t0 + timedelta(seconds=18), t0 + timedelta(seconds=18)),
        9: (new_start, new_end),
    }
    assert _fetch_times(db_conn, ext_online) == {
        1: (t0 + timedelta(seconds=1), t0 + timedelta(seconds=1)),
        2: (t0 + timedelta(seconds=1), t0 + timedelta(seconds=1)),
        3: (t0 + timedelta(seconds=1), t0 + timedelta(seconds=5)),
        4: (t0 + timedelta(seconds=5), t0 + timedelta(seconds=5)),
    }
    assert _fetch_times(db_conn, ext_offline) == {
        1: (None, None),
        2: (None, None),
    }


async def test_backfill_derives_native_and_external_times_idempotently_and_reports_unresolved(
    db_conn: psycopg.Connection,
    db_url: str,
) -> None:
    epoch_ts = datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
    t0 = datetime(2026, 12, 3, 10, 0, 0, tzinfo=UTC)
    native_agent, native_items, new_start, new_end = _seed_native_fixture(db_conn, epoch_ts, t0)
    ext_online, ext_in_key, ext_rep_key, ext_offline = _seed_external_fixtures(db_conn, epoch_ts)
    native_reader = _make_fake_native_reader(native_items)
    external_fetcher = _make_fake_external_fetcher(ext_in_key, ext_rep_key, t0)

    with pytest.raises(psycopg.errors.CheckViolation), db_conn.transaction():
        skey = source_key(native_agent, "backfill-test", "new-null-rejected", "turn_opened")
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_events("
            "agent_id,seq,epoch,context_id,kind,source_key,semantic_digest,"
            "provenance,visible,quote_eligible,started_at,ended_at) "
            "VALUES (%s,99,0,%s,'turn_opened',%s,%s,'host',false,false,NULL,NULL)",
            (native_agent, uuid4(), key_bytes(skey), sha256(skey.encode()).digest()),
        )

    dry = await backfill_all(
        db_url,
        agent_ids=(native_agent, ext_online, ext_offline),
        dry_run=True,
        native_reader=native_reader,
        external_fetcher=external_fetcher,
    )
    assert dry.updated_rows == 11
    assert dry.skipped_timed == 3
    assert dry.unresolved_rows == 2
    assert [u.agent_id for u in dry.unresolved_agents] == [ext_offline]
    assert dry.unresolved_agents[0].by_date_reason[("2026-12-01", "offline")] == 1
    assert _fetch_times(db_conn, native_agent)[2] == (None, None)

    committed = await backfill_all(
        db_url,
        agent_ids=(native_agent, ext_online, ext_offline),
        dry_run=False,
        native_reader=native_reader,
        external_fetcher=external_fetcher,
    )
    assert committed.updated_rows == 11
    assert committed.unresolved_rows == 2
    assert committed.unresolved_agents[0].agent_id == ext_offline
    assert committed.unresolved_agents[0].reasons["offline"] >= 1
    assert committed.unresolved_agents[0].by_date_reason[("2026-12-01", "offline")] == 1
    _assert_backfilled_times(
        db_conn,
        native_agent=native_agent,
        ext_online=ext_online,
        ext_offline=ext_offline,
        epoch_ts=epoch_ts,
        t0=t0,
        new_start=new_start,
        new_end=new_end,
    )

    rerun = await backfill_all(
        db_url,
        agent_ids=(native_agent, ext_online, ext_offline),
        dry_run=False,
        native_reader=native_reader,
        external_fetcher=external_fetcher,
    )
    assert rerun.updated_rows == 0
    assert rerun.unresolved_rows == 2
