from __future__ import annotations

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from base.agents.recovery.breaker import (
    HALT_AFTER_CONSECUTIVE_PERMANENT_REJECTS,
    PERMANENT_REJECT_REASON_BILLING,
    RECOVERY_BREAKER_CLEAR,
    SUPPRESS_REASON_PERMANENT_REJECT,
    clear_permanent_reject_halt,
    record_permanent_reject_turn,
)
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from base.lm.catalog import ModelCatalog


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
