from __future__ import annotations

from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from base.agents.recovery.breaker import (
    FRESH_RECOVERY_CHAT,
    HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS,
    HALT_REASON_PREPARATION_IMPORT,
    HALT_REASON_TURN_STALLED,
    OPERATOR_RECOVERY_SOURCE,
    PERMANENT_REJECT_REASON_BILLING,
    RECOVERY_BREAKER_CLEAR,
    SUPPRESS_REASON_PERMANENT_REJECT,
    admit_pending_wake,
    clear_permanent_reject_halt,
    is_operator_recovery_source,
    record_harness_halt,
    record_permanent_reject_turn,
)
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from base.sessions.pty.tests.pty_service import pty_service as pty_service
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from ops.rpc_schemas import ReleaseAgentRequest
from services.agent_runner.agent_host.lifecycle.release import release_resources
from services.wake.delivery_watchdog.daemon import observe_recovery_halts


def test_clear_literal_matches_the_halt_threshold() -> None:
    assert f"permanent_reject_streak < {HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS}" == (
        RECOVERY_BREAKER_CLEAR
    )


async def test_record_increments_and_halt_suppresses_until_human(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )

    assert await record_permanent_reject_turn(aops_pool, aid, PERMANENT_REJECT_REASON_BILLING) == 1
    reason_row = db_conn.execute(
        "SELECT last_permanent_reject_reason FROM agents_meta WHERE id = %s", (aid,)
    ).fetchone()
    assert reason_row == (PERMANENT_REJECT_REASON_BILLING,)
    row = db_conn.execute(
        "SELECT wake_suppress_reason, "
        "EXTRACT(EPOCH FROM (wake_suppressed_until - clock_timestamp())) "
        "FROM agents_meta WHERE id = %s",
        (aid,),
    ).fetchone()
    assert row is not None
    initial_window = db_conn.execute(
        "SELECT wake_suppressed_until FROM agents_meta WHERE id = %s", (aid,)
    ).fetchone()
    reason, window_s = row
    assert reason == SUPPRESS_REASON_PERMANENT_REJECT
    assert window_s > 300 * 24 * 3600.0

    assert await record_permanent_reject_turn(aops_pool, aid, PERMANENT_REJECT_REASON_BILLING) == 2
    assert (
        db_conn.execute(
            "SELECT wake_suppressed_until FROM agents_meta WHERE id = %s", (aid,)
        ).fetchone()
        == initial_window
    )


async def test_halt_replaces_another_reasons_window(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    db_conn.execute(
        "UPDATE agents_meta SET wake_suppressed_until = now() + interval '1 hour', "
        "wake_suppress_reason = 'resurrect_failed' WHERE id = %s",
        (aid,),
    )
    db_conn.commit()

    assert await record_permanent_reject_turn(aops_pool, aid, PERMANENT_REJECT_REASON_BILLING) == 1
    row = db_conn.execute(
        "SELECT wake_suppress_reason, wake_suppressed_until > now() + interval '300 days' "
        "FROM agents_meta WHERE id = %s",
        (aid,),
    ).fetchone()
    assert row == (SUPPRESS_REASON_PERMANENT_REJECT, True)


async def test_record_requires_the_agent_row(aops_pool: AsyncConnectionPool) -> None:
    with pytest.raises(RuntimeError, match="disappeared"):
        await record_permanent_reject_turn(aops_pool, 999_999_999, PERMANENT_REJECT_REASON_BILLING)


def test_billing_reason_literal_matches_the_circuit_reason() -> None:
    from agent.state_channels import CIRCUIT_REASON_BILLING

    assert CIRCUIT_REASON_BILLING == PERMANENT_REJECT_REASON_BILLING


# meiva:note
# Clearing the halt takes its own window with it, and only its own (#5667). A cleared streak
# beside a 3650-day window reads healthy to the breaker and suppressed to every window reader;
# a stranded-wake cooldown on the same column belongs to another writer and must survive.
async def test_clearing_the_halt_takes_the_breaker_window_and_leaves_the_cooldown(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    from base.db.transaction import async_write_transaction

    halted = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    assert (
        await record_permanent_reject_turn(aops_pool, halted, PERMANENT_REJECT_REASON_BILLING) == 1
    )

    cooling = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    db_conn.execute(
        "UPDATE agents_meta SET permanent_reject_streak = 1, "
        "wake_suppressed_until = now() + interval '5 minutes', "
        "wake_suppress_reason = 'stranded_wake' WHERE id = %s",
        (cooling,),
    )
    db_conn.commit()

    async with async_write_transaction(aops_pool) as conn, conn.cursor() as cur:
        await clear_permanent_reject_halt(cur, halted)
        await clear_permanent_reject_halt(cur, cooling)

    assert db_conn.execute(
        "SELECT permanent_reject_streak, last_permanent_reject_reason, "
        "wake_suppressed_until, wake_suppress_reason FROM agents_meta WHERE id = %s",
        (halted,),
    ).fetchone() == (0, None, None, None)
    assert db_conn.execute(
        "SELECT permanent_reject_streak, wake_suppressed_until > now(), wake_suppress_reason "
        "FROM agents_meta WHERE id = %s",
        (cooling,),
    ).fetchone() == (0, True, "stranded_wake")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("user", True),
        ("agent:<peer>", True),
        ("agent:<self>", False),
        ("agent:", False),
        ("agent:abc", False),
        ("external_agent:codex", True),
        ("external_agent:codex:1", True),
        ("external_agent:", False),
        ("unknown:caller", False),
        ("watcher:1", False),
        ("shell:1", False),
        ("schedule:1", False),
        ("self", False),
        ("system", False),
        ("system:restart", False),
        ("system:maintenance", False),
        ("stranded_wake", False),
        ("", False),
    ],
)
def test_operator_source_whitelist_matches_between_python_and_sql(
    redis_url: str,
    db_conn: psycopg.Connection,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    source: str,
    expected: bool,
) -> None:
    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    actual_source = {"agent:<self>": f"agent:{aid}", "agent:<peer>": f"agent:{aid + 1}"}.get(
        source, source
    )
    assert is_operator_recovery_source(actual_source, aid) is expected
    row = db_conn.execute(
        sql.SQL(
            "SELECT ({pred}) FROM agents_meta "
            "CROSS JOIN (SELECT %s::text AS source) AS m WHERE agents_meta.id = %s"
        ).format(pred=sql.SQL(OPERATOR_RECOVERY_SOURCE)),
        (actual_source, aid),
    ).fetchone()
    assert row == (expected,)


@pytest.mark.parametrize("insert_before_halt", [False, True])
async def test_cross_transaction_operator_chat_is_not_masked_by_halt_clock(
    redis_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    insert_before_halt: bool,
) -> None:
    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    pre_row = db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source) "
        "VALUES(%s,'committed before halt','chat','user') RETURNING id",
        (aid,),
    ).fetchone()
    assert pre_row is not None
    pre_id = int(pre_row[0])
    db_conn.commit()

    async with aops_pool.connection() as chat_conn, chat_conn.transaction():
        await chat_conn.execute("SELECT now()")
        if insert_before_halt:
            raced_row = await (
                await chat_conn.execute(
                    "INSERT INTO inbound_messages(agent_id,content,kind,source) "
                    "VALUES(%s,'concurrent chat','chat','user') RETURNING id",
                    (aid,),
                )
            ).fetchone()
        else:
            raced_row = None

        async with aops_pool.connection() as halt_conn, halt_conn.transaction():
            await halt_conn.execute("SELECT pg_sleep(0.002)")
            await record_harness_halt(halt_conn, aid, HALT_REASON_TURN_STALLED)

        if raced_row is None:
            raced_row = await (
                await chat_conn.execute(
                    "INSERT INTO inbound_messages(agent_id,content,kind,source) "
                    "VALUES(%s,'concurrent chat','chat','user') RETURNING id",
                    (aid,),
                )
            ).fetchone()
        assert raced_row is not None
        raced_id = int(raced_row[0])

    check = db_conn.execute(
        sql.SQL(
            "SELECT m.id, m.created_at < agents_meta.recovery_halted_at, "
            "m.recovery_held_at IS NULL, ({fresh}) "
            "FROM inbound_messages m JOIN agents_meta ON agents_meta.id = m.agent_id "
            "WHERE m.id = ANY(%s) ORDER BY m.id"
        ).format(fresh=sql.SQL(FRESH_RECOVERY_CHAT)),
        ([pre_id, raced_id],),
    ).fetchall()
    assert check == [
        (pre_id, True, False, False),
        (raced_id, True, True, True),
    ]
    assert await admit_pending_wake(aops_pool, aid) is True
    assert db_conn.execute(
        "SELECT permanent_reject_streak, recovery_halted_at FROM agents_meta WHERE id = %s",
        (aid,),
    ).fetchone() == (0, None)


@pytest.mark.parametrize(
    "reason",
    [
        HALT_REASON_PREPARATION_IMPORT,
        HALT_REASON_TURN_STALLED,
        PERMANENT_REJECT_REASON_BILLING,
    ],
)
@pytest.mark.usefixtures("pty_service")
async def test_release_clears_active_recovery_halt_from_watchdog(
    db_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    event_bus: EventBus,
    unit_home: Path,
    emitted_events: EmittedEvents,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    reason: str,
) -> None:
    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    if reason == PERMANENT_REJECT_REASON_BILLING:
        assert await record_permanent_reject_turn(aops_pool, aid, reason) == 1
    else:
        async with aops_pool.connection() as conn, conn.transaction():
            await record_harness_halt(conn, aid, reason)

    with ConnectionPool(
        conninfo=db_url,
        connection_class=psycopg.Connection,
        min_size=1,
        max_size=2,
        open=True,
    ) as sync_pool:
        observe_recovery_halts(sync_pool)
        assert [e.attributes for e in emitted_events.named("recovery_breaker_active")] == [
            {"count": 1}
        ]

        _ = await release_resources(
            aid,
            ReleaseAgentRequest(hide=True),
            pool=aops_pool,
            bus=event_bus,
            machine=machine_identity.name(),
            home=unit_home,
        )

        assert db_conn.execute(
            "SELECT permanent_reject_streak, recovery_halted_at, last_permanent_reject_reason, "
            "wake_suppress_reason FROM agents_meta WHERE id = %s",
            (aid,),
        ).fetchone() == (0, None, None, None)

        before_after_release = len(emitted_events.named("recovery_breaker_active"))
        observe_recovery_halts(sync_pool)
        assert len(emitted_events.named("recovery_breaker_active")) == before_after_release
