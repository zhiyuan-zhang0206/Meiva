from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.ownership.hosted import admit_hosted_runtime
from base.agents.epochs.write import SwitchFacts, harness_switch
from base.agents.messages.harness_input_key import HANDBACK_COUNT_FIELD
from base.agents.messages.inbound import (
    EXTERNAL_ATTEMPT_EPOCH,
    EXTERNAL_DEFERRED,
    EXTERNAL_LATE_RECORD_CHECK,
    EXTERNAL_RESERVATION_FIELD,
)
from base.agents.recovery.breaker import (
    HALT_REASON_TURN_STALLED,
    admit_pending_wake,
    record_harness_halt,
)
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.lm.catalog import ModelCatalog
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows


@pytest.mark.parametrize(
    ("kind", "source", "state", "status"),
    [
        ("chat", "user", "pending", "idling"),
        ("chat", "agent:{peer}", "pending", "idling"),
        ("chat", "external_agent:codex", "pending", "idling"),
        ("restart", "agent:{peer}", "pending", "idling"),
        ("restart", "self", "claimed", "running"),
    ],
)
async def test_pending_scan_and_admission_share_the_breaker(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    kind: str,
    source: str,
    state: str,
    status: str,
    redis_url: str,
) -> None:
    aid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source) "
        "VALUES(%s,'pre-halt chat','chat','user')",
        (aid,),
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET status=%s, harness='antigravity', "
        "last_turn_fatal_at=now() - interval '1 hour' WHERE id=%s",
        (status, aid),
    )
    db_conn.commit()
    async with aops_pool.connection() as conn:
        await record_harness_halt(conn, aid, HALT_REASON_TURN_STALLED)
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status,payload) VALUES "
        "(%s,'handed back','chat','user','pending',jsonb_build_object(%s::text,1)), "
        "(%s,'notification','chat','system:notice','pending',NULL), "
        "(%s,'watcher','chat','watcher:1','pending',NULL), "
        "(%s,'shell','chat','shell:1','pending',NULL), "
        "(%s,'schedule','chat','schedule:1','pending',NULL), "
        "(%s,'self agent','chat',%s,'pending',NULL), "
        "(%s,'maintenance','restart','system:maintenance','pending',NULL), "
        "(%s,'self restart','restart',%s,'pending',NULL), "
        "(%s,'reconcile later','chat','user','claimed',NULL)",
        (
            aid,
            HANDBACK_COUNT_FIELD,
            aid,
            aid,
            aid,
            aid,
            aid,
            f"agent:{aid}",
            aid,
            aid,
            f"agent:{aid}",
            aid,
        ),
    )
    db_conn.commit()

    assert await scan_rows(aops_pool, machine_identity.name()) == []
    assert not await admit_pending_wake(aops_pool, aid)

    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status) "
        "VALUES(%s,'explicit input',%s,%s,%s)",
        (aid, kind, source.format(peer=aid + 1), state),
    )
    db_conn.commit()
    assert await scan_rows(aops_pool, machine_identity.name()) == [aid]
    assert await admit_pending_wake(aops_pool, aid)
    assert db_conn.execute(
        "SELECT permanent_reject_streak FROM agents_meta WHERE id=%s", (aid,)
    ).fetchone() == (0 if kind == "chat" else 1,)


@pytest.mark.parametrize("harness", ["meiva", "antigravity"])
async def test_pending_scan_and_admission_ignore_retired_heartbeat_inbounds(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    harness: str,
    redis_url: str,
) -> None:
    del redis_url
    aid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    _ = db_conn.execute(
        "UPDATE agents_meta SET status='idling', harness=%s WHERE id=%s", (harness, aid)
    )
    hb = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status) "
        "VALUES(%s,'Heartbeat. Review.','heartbeat','system','pending') RETURNING id",
        (aid,),
    ).fetchone()
    assert hb is not None
    db_conn.commit()

    assert await scan_rows(aops_pool, machine_identity.name()) == []
    assert (
        await admit_hosted_runtime(aops_pool, aid, machine_identity.name(), uuid4(), db=database)
        is None
    )

    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status) "
        "VALUES(%s,'real chat','chat','user','pending')",
        (aid,),
    )
    db_conn.commit()

    assert await scan_rows(aops_pool, machine_identity.name()) == [aid]
    assert (
        await admit_hosted_runtime(aops_pool, aid, machine_identity.name(), uuid4(), db=database)
        is not None
    )


@pytest.mark.parametrize(
    ("harness", "attempt", "wake", "admit"),
    [
        pytest.param("antigravity", {EXTERNAL_ATTEMPT_EPOCH: 0}, False, False, id="retired"),
        pytest.param(
            "antigravity",
            {EXTERNAL_ATTEMPT_EPOCH: 0, EXTERNAL_LATE_RECORD_CHECK: {}},
            False,
            False,
            id="retired-late-record",
        ),
        pytest.param(
            "antigravity",
            {EXTERNAL_ATTEMPT_EPOCH: 0, EXTERNAL_RESERVATION_FIELD: True},
            True,
            True,
            id="refundable",
        ),
        pytest.param("antigravity", {}, True, True, id="legacy"),
        pytest.param("antigravity", {EXTERNAL_ATTEMPT_EPOCH: 1}, True, True, id="active"),
        pytest.param(
            "antigravity",
            {EXTERNAL_ATTEMPT_EPOCH: 1, EXTERNAL_DEFERRED: True, EXTERNAL_LATE_RECORD_CHECK: {}},
            True,
            True,
            id="active-late-record",
        ),
        pytest.param(
            "meiva",
            {
                EXTERNAL_ATTEMPT_EPOCH: 0,
                "native_claim_lease": "00000000-0000-0000-0000-000000000001",
            },
            False,
            True,
            id="native-owned",
        ),
    ],
)
async def test_pending_scan_and_admission_match_the_external_claim_epoch(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    harness: str,
    attempt: dict[str, object],
    wake: bool,
    admit: bool,
    redis_url: str,
) -> None:
    del redis_url
    aid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    _ = db_conn.execute("UPDATE agents_meta SET status='idling' WHERE id=%s", (aid,))
    _ = db_conn.execute(
        "UPDATE agent_harness_epochs SET harness='codex' WHERE agent_id=%s AND seq=0", (aid,)
    )
    for query, params in harness_switch(aid, SwitchFacts(harness, None, "user", None, None, None)):
        _ = db_conn.execute(query, params)
    _ = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,status,claimed_at,payload) "
        "VALUES(%s,'same message','chat','user','claimed',now(),%s)",
        (aid, Jsonb(attempt)),
    )
    db_conn.commit()

    expected = [aid] if wake else []
    for _ in range(3):
        assert await scan_rows(aops_pool, machine_identity.name()) == expected
    admitted = await admit_hosted_runtime(
        aops_pool, aid, machine_identity.name(), uuid4(), db=database
    )
    assert (admitted is not None) is admit
    assert db_conn.execute(
        "SELECT status,payload FROM inbound_messages WHERE agent_id=%s", (aid,)
    ).fetchall() == [("claimed", attempt)]
