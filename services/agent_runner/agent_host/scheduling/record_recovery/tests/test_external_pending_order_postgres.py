from __future__ import annotations

import json
from pathlib import Path
from typing import cast
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_record_writer
from agent.runtime.external.harness_foreground import Handed
from agent.runtime.external.harness_inbox import (
    commit_handed,
    commit_reconciled,
    defer_reconciliation,
    mark_input_group,
    reserve_head_batch,
)
from base.agents.context import MeivaContext
from base.agents.inbox.rows import list_pending_inbounds
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db import create_agent
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session.transcript.record_file import UnreadRows
from services.agent_runner.agent_host.runtime_timeline import external_timeline_origin, timeline_id
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCandidate,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    RECORD,
    BindingSpec,
    PreparedSource,
    SourceRegistration,
)
from services.agent_runner.agent_host.scheduling.record_recovery.owner import OwnerRecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.scanner import RecordRecovery
from services.agent_runner.agent_host.scheduling.record_recovery.store import RecordStore
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import RecordTimeline

_RECORDINGS = (
    Path(__file__).resolve().parents[6] / "tests/fixtures/runtime_timeline/recorded/claude_code"
)
_MACHINE = "claude-pending-order"
_SESSION = "claude-pending-order"
_PRIMARY = "primary-input"
_MERGED = "merged-input"


@pytest.mark.parametrize("sealed_first", [False, True], ids=["ack-first", "seal-first"])
@pytest.mark.parametrize("merged", [False, True], ids=["single", "merged"])
async def test_claude_input_leaves_pending_after_ack_and_record_seal(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    tmp_path: Path,
    sealed_first: bool,
    merged: bool,
) -> None:
    agent_id = _create_claude_agent(db_conn)
    owner = await admit_record_writer(aops_pool, agent_id, _MACHINE, uuid4(), home=tmp_path)
    assert owner is not None
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=owner, harness=Harness.CLAUDE_CODE)
    record = tmp_path / "claude.jsonl"
    primary, *peers = _stage_record_inputs(db_conn, agent_id, record, merged=merged)
    reserved = await reserve_head_batch(ctx, agent_id, direct=True)
    assert {row.id for row in reserved} == {primary, *peers}
    _ = await mark_input_group(ctx, agent_id, [primary], _PRIMARY, direct=True)
    handed = [Handed(_PRIMARY, primary)]
    if peers:
        _ = await mark_input_group(ctx, agent_id, peers, _MERGED, direct=True)
        handed.append(Handed(_MERGED, peers[0], carried=tuple(peers[1:])))
        assert set(await defer_reconciliation(ctx, agent_id, handed)) == {primary, *peers}

    recovery = await _recovery(aops_pool, ctx, record)

    async def acknowledge() -> None:
        if merged:
            await commit_reconciled(ctx, agent_id, handed, direct=True)
        else:
            await commit_handed(ctx, agent_id, handed, direct=True)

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


def _create_claude_agent(conn: psycopg.Connection) -> int:
    agent_id = create_agent(conn)
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness) VALUES (%s,'idling',%s,'claude_code')",
        (agent_id, _MACHINE),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'claude_code','birth')",
        (agent_id,),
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
    pool: AsyncConnectionPool, ctx: MeivaContext, record: Path
) -> OwnerRecordRecovery:
    owner = ctx.original_incarnation
    assert owner is not None
    binding = BindingSpec(uuid4(), owner.agent_id, 0, _SESSION, "claude_code", _MACHINE, 0, 1)
    store = RecordStore(
        pool, produce_timeline=RecordTimeline(UserDeliveryMode.PREFIX, UnreadRows())
    )
    assert await store.register(
        owner,
        binding,
        sources=(
            SourceRegistration(
                RECORD, f"claude:{_SESSION}", record, _SESSION, ZERO_CUT, ZERO_CUT, ZERO_CUT
            ),
        ),
        writer_closed=True,
    )
    scanner = RecordRecovery(
        store,
        budget=ReadBudget(max_bytes=8192, max_rows=32, max_prefix_bytes=8192),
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
