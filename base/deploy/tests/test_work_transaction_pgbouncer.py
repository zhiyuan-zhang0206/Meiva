from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace

import psycopg
import pytest
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import DbConfig, db_config_from_settings
from base.deploy.tests.containers import postgres
from base.deploy.tests.pgbouncer import admin_console_url, pgbouncer_available, pgbouncer_in_front

pytestmark = pytest.mark.skipif(
    not pgbouncer_available(), reason="pgbouncer not installed (brew/apt install pgbouncer)"
)

_WORK_SETTINGS = (
    "SELECT pg_backend_pid(), current_setting('search_path'), current_setting('statement_timeout')"
)


def _pooled_config(pooled: str) -> DbConfig:
    return replace(db_config_from_settings(), db_url=pooled, pgbouncer_enabled=True)


def _active_pgbouncer_servers(pooled: str) -> list[tuple[object, ...]]:
    with psycopg.connect(admin_console_url(pooled), autocommit=True) as console:
        cursor = console.execute("SHOW SERVERS")
        columns = [column.name for column in cursor.description or ()]
        state_index = columns.index("state")
        return [row for row in cursor.fetchall() if row[state_index] == "active"]


def _assert_single_slot_released(pooled: str) -> None:
    assert _active_pgbouncer_servers(pooled) == []
    with psycopg.connect(
        pooled,
        autocommit=True,
        prepare_threshold=None,
        connect_timeout=3,
    ) as probe:
        assert probe.execute("SELECT 1").fetchone() == (1,)


async def _assert_single_slot_released_async(pooled: str) -> None:
    assert _active_pgbouncer_servers(pooled) == []
    async with await asyncio.wait_for(
        psycopg.AsyncConnection.connect(
            pooled,
            autocommit=True,
            prepare_threshold=None,
            connect_timeout=3,
        ),
        timeout=3,
    ) as probe:
        cursor = await asyncio.wait_for(probe.execute("SELECT 1"), timeout=3)
        assert await cursor.fetchone() == (1,)


def test_sync_autocommit_and_pipeline_release_pgbouncer_backend_without_25p01(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    notices: list[psycopg.errors.Diagnostic] = []
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=1) as pooled,
    ):
        db = Database(_pooled_config(pooled), gate=database_gate)
        with db.connect(autocommit=True) as conn:
            conn.add_notice_handler(notices.append)
            for _ in range(10):
                row = conn.execute(_WORK_SETTINGS).fetchone()
                assert row is not None and row[1:] == ('"$user", public', "1min")
                _assert_single_slot_released(pooled)

            for _ in range(10):
                with conn.pipeline() as pipeline:
                    first = conn.execute(_WORK_SETTINGS)
                    pipeline.sync()
                    row = first.fetchone()
                    assert row is not None and row[1:] == ('"$user", public', "1min")
                _assert_single_slot_released(pooled)

            for _ in range(5):
                with conn.pipeline():
                    pending = conn.execute(_WORK_SETTINGS)
                row = pending.fetchone()
                assert row is not None and row[1:] == ('"$user", public', "1min")
                _assert_single_slot_released(pooled)

            with conn.cursor() as cur:
                cur.executemany("SELECT %s::int", [(1,), (2,)])
            _assert_single_slot_released(pooled)

            with pytest.raises(psycopg.errors.DivisionByZero):
                _ = conn.execute("SELECT 1 / 0")
            _assert_single_slot_released(pooled)

            with pytest.raises(RuntimeError, match="abort sync pipeline"), conn.pipeline():
                _ = conn.execute(_WORK_SETTINGS)
                raise RuntimeError("abort sync pipeline")
            assert conn.info.pipeline_status == psycopg.pq.PipelineStatus.OFF
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            _assert_single_slot_released(pooled)

            with pytest.raises(psycopg.errors.DivisionByZero), conn.pipeline():
                _ = conn.execute("SELECT 1 / 0")
            assert conn.info.pipeline_status == psycopg.pq.PipelineStatus.OFF
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            _assert_single_slot_released(pooled)

            recovered = conn.execute(_WORK_SETTINGS).fetchone()
            assert recovered is not None and recovered[1:] == ('"$user", public', "1min")
            _assert_single_slot_released(pooled)

    assert [n for n in notices if n.sqlstate == "25P01"] == []


async def test_async_autocommit_and_pipeline_release_pgbouncer_backend_without_25p01(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    notices: list[psycopg.errors.Diagnostic] = []
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=1) as pooled,
    ):
        db = Database(_pooled_config(pooled), gate=database_gate)
        async with (
            db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=5) as pool,
            pool.connection() as conn,
        ):
            conn.add_notice_handler(notices.append)
            for _ in range(10):
                row = await (await conn.execute(_WORK_SETTINGS)).fetchone()
                assert row is not None and row[1:] == ('"$user", public', "1min")
                await _assert_single_slot_released_async(pooled)

            for _ in range(10):
                async with conn.pipeline() as pipeline:
                    first = await conn.execute(_WORK_SETTINGS)
                    await pipeline.sync()
                    row = await first.fetchone()
                    assert row is not None and row[1:] == ('"$user", public', "1min")
                await _assert_single_slot_released_async(pooled)

            for _ in range(5):
                async with conn.pipeline():
                    pending = await conn.execute(_WORK_SETTINGS)
                row = await pending.fetchone()
                assert row is not None and row[1:] == ('"$user", public', "1min")
                await _assert_single_slot_released_async(pooled)

            async with conn.cursor() as cur:
                await cur.executemany("SELECT %s::int", [(1,), (2,)])
            await _assert_single_slot_released_async(pooled)

            with pytest.raises(psycopg.errors.DivisionByZero):
                _ = await conn.execute("SELECT 1 / 0")
            await _assert_single_slot_released_async(pooled)

            with pytest.raises(RuntimeError, match="abort async pipeline"):
                async with conn.pipeline():
                    _ = await conn.execute(_WORK_SETTINGS)
                    raise RuntimeError("abort async pipeline")
            assert conn.info.pipeline_status == psycopg.pq.PipelineStatus.OFF
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            await _assert_single_slot_released_async(pooled)

            with pytest.raises(psycopg.errors.DivisionByZero):
                async with conn.pipeline():
                    _ = await conn.execute("SELECT 1 / 0")
            assert conn.info.pipeline_status == psycopg.pq.PipelineStatus.OFF
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            await _assert_single_slot_released_async(pooled)

            recovered = await (await conn.execute(_WORK_SETTINGS)).fetchone()
            assert recovered is not None and recovered[1:] == ('"$user", public', "1min")
            await _assert_single_slot_released_async(pooled)

    assert [n for n in notices if n.sqlstate == "25P01"] == []


async def _interleaved_worker(
    pool: AsyncConnectionPool[psycopg.AsyncConnection[TupleRow]],
    worker_id: int,
    notices: list[psycopg.errors.Diagnostic],
) -> None:
    base = worker_id * 10
    async with pool.connection() as conn:
        conn.add_notice_handler(notices.append)
        try:
            settings = await (await conn.execute(_WORK_SETTINGS)).fetchone()
            assert settings is not None and settings[1:] == ('"$user", public', "1min")
            _ = await conn.execute(
                "INSERT INTO public.concurrent_work_probe (id, kind) VALUES (%s, 'auto')",
                (base + 1,),
            )
            async with conn.transaction():
                _ = await conn.execute(
                    "INSERT INTO public.concurrent_work_probe (id, kind) VALUES (%s, 'commit')",
                    (base + 2,),
                )
            with contextlib.suppress(RuntimeError):
                async with conn.transaction():
                    _ = await conn.execute(
                        "INSERT INTO public.concurrent_work_probe (id, kind) "
                        "VALUES (%s, 'rollback')",
                        (base + 3,),
                    )
                    raise RuntimeError("intentional rollback")
            async with conn.pipeline() as pipeline:
                check = await conn.execute(_WORK_SETTINGS)
                _ = await conn.execute(
                    "INSERT INTO public.concurrent_work_probe (id, kind) VALUES (%s, 'pipeline')",
                    (base + 4,),
                )
                await pipeline.sync()
                row = await check.fetchone()
                assert row is not None and row[1:] == ('"$user", public', "1min")
        finally:
            conn.remove_notice_handler(notices.append)


async def test_16_coroutines_interleaved_read_write_rollback_under_pool_size_2(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    notices: list[psycopg.errors.Diagnostic] = []
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=2) as pooled,
    ):
        with psycopg.connect(pg_url, autocommit=True) as admin:
            _ = admin.execute(
                "CREATE TABLE public.concurrent_work_probe (id int PRIMARY KEY, kind text NOT NULL)"
            )
        db = Database(_pooled_config(pooled), gate=database_gate)
        async with db.async_pool(AsyncConnectionPool, min_size=2, max_size=8, timeout=10) as pool:
            _ = await asyncio.gather(*(_interleaved_worker(pool, i, notices) for i in range(16)))

        assert _active_pgbouncer_servers(pooled) == []
        with psycopg.connect(pg_url, autocommit=True) as verify:
            rows = verify.execute(
                "SELECT id, kind FROM public.concurrent_work_probe ORDER BY id"
            ).fetchall()
        expected = [
            (i * 10 + offset, kind)
            for i in range(16)
            for offset, kind in ((1, "auto"), (2, "commit"), (4, "pipeline"))
        ]
        assert rows == expected
        assert [n for n in notices if n.sqlstate == "25P01"] == []
