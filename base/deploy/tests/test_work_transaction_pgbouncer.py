from __future__ import annotations

import asyncio
import contextlib
import socket
from collections.abc import AsyncGenerator
from dataclasses import replace
from urllib.parse import urlsplit

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.cluster.dataplane.pg_tools import throwaway_postgres
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import DbConfig, db_config_from_settings
from base.deploy.tests.containers import postgres
from base.deploy.tests.pgbouncer import admin_console_url, pgbouncer_in_front
from base.host.boundary.untyped import object_sequence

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

            with pytest.raises(KeyboardInterrupt), conn.pipeline():
                raise KeyboardInterrupt
            assert conn.closed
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


# meiva:link docs/history/2026-12-11/pgbouncer-configuration-activation.md
@contextlib.asynccontextmanager
async def _withhold_first_sync(
    pooled: str,
    blocked: asyncio.Future[asyncio.StreamWriter],
    disconnected: asyncio.Future[bytes],
    *,
    after_execute: bool,
) -> AsyncGenerator[str]:
    upstream = urlsplit(pooled)

    async def forward(client: asyncio.StreamReader, server: asyncio.StreamWriter) -> None:
        length = await client.readexactly(4)
        server.write(length + await client.readexactly(int.from_bytes(length, "big") - 4))
        executed = False
        while True:
            kind = await client.readexactly(1)
            length = await client.readexactly(4)
            payload = await client.readexactly(int.from_bytes(length, "big") - 4)
            executed |= kind == b"E"
            if kind == b"S" and (executed or not after_execute) and not blocked.done():
                blocked.set_result(server)
                disconnected.set_result(await client.read())
                server.close()
                return
            server.write(kind + length + payload)
            await server.drain()

    async def relay(client: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reader, server = await asyncio.open_connection(upstream.hostname, upstream.port)
        try:
            async with asyncio.TaskGroup() as group:
                request = group.create_task(forward(client, server))
                while data := await reader.read(65536):
                    writer.write(data)
                    await writer.drain()
                _ = request.cancel()
        except* asyncio.IncompleteReadError:
            server.close()
        finally:
            server.close()
            writer.close()
            await server.wait_closed()
            await writer.wait_closed()

    async with await asyncio.start_server(relay, "127.0.0.1", 0) as listener:
        port = object_sequence(listener.sockets[0].getsockname())[1]
        assert isinstance(port, int)
        yield make_conninfo(pooled, port=port, sslmode="disable", gssencmode="disable")


async def _wait_for_client_read(pg_url: str) -> int:
    async with await psycopg.AsyncConnection.connect(pg_url, autocommit=True) as observer:
        while True:
            cursor = await observer.execute(
                "SELECT pid FROM pg_stat_activity WHERE state = 'active'"
                " AND wait_event = 'ClientRead' AND query = 'SELECT $1::int'"
            )
            row = await cursor.fetchone()
            if row is not None:
                pid = object_sequence(row)[0]
                assert isinstance(pid, int)
                return pid
            await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def _sync_gap_pool(
    throwaway_config: ThrowawayConfig,
    gate: ProcessDbGate,
    timer: str = "",
    *,
    after_execute: bool = True,
) -> AsyncGenerator[
    tuple[
        str,
        AsyncConnectionPool[psycopg.AsyncConnection[TupleRow]],
        asyncio.Future[asyncio.StreamWriter],
        asyncio.Future[bytes],
    ]
]:
    with throwaway_postgres(
        "CREATE TABLE deployment_state (id integer, min_code_version bigint)",
        config=throwaway_config,
    ) as pg_url:
        if timer == "postgres":
            with psycopg.connect(pg_url, autocommit=True) as admin:
                _ = admin.execute("ALTER ROLE meiva_citest SET transaction_timeout = '2s'")
        with pgbouncer_in_front(pg_url, pool_size=1) as pooled:
            if timer == "pgbouncer":
                with psycopg.connect(admin_console_url(pooled), autocommit=True) as admin:
                    _ = admin.execute("SET transaction_timeout = 2")
            blocked: asyncio.Future[asyncio.StreamWriter] = asyncio.Future()
            disconnected: asyncio.Future[bytes] = asyncio.Future()
            async with _withhold_first_sync(
                pooled, blocked, disconnected, after_execute=after_execute
            ) as target:
                db = Database(_pooled_config(target), gate=gate)
                async with db.async_pool(
                    AsyncConnectionPool, min_size=0, max_size=1, timeout=4
                ) as pool:
                    yield pg_url, pool, blocked, disconnected


@pytest.mark.parametrize("caller_deadline", [False, True])
async def test_cancel_before_sync_discards_the_pool_connection(
    postgres_access: None,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
    caller_deadline: bool,
) -> None:
    async with _sync_gap_pool(throwaway_config, database_gate) as (
        pg_url,
        pool,
        blocked,
        disconnected,
    ):
        async with pool.connection() as interrupted:
            deadline = asyncio.timeout(None)

            async def execute() -> None:
                async with deadline:
                    _ = await interrupted.execute("SELECT %s::int", (42,))

            task = asyncio.create_task(execute())
            try:
                async with asyncio.timeout(3):
                    _ = await asyncio.shield(blocked)
                    _ = await _wait_for_client_read(pg_url)
                if caller_deadline:
                    deadline.reschedule(asyncio.get_running_loop().time())
                else:
                    _ = task.cancel()
                expected = TimeoutError if caller_deadline else asyncio.CancelledError
                with pytest.raises(expected):
                    await asyncio.wait_for(asyncio.shield(task), timeout=2)
                assert task.done() and interrupted.closed
                assert await asyncio.wait_for(disconnected, timeout=2) == b""
            finally:
                await _close_interrupted_test_query(task, blocked, interrupted)

        async with pool.connection() as fresh:
            assert fresh is not interrupted
            assert await (await fresh.execute("SELECT %s::int", (42,))).fetchone() == (42,)


async def test_cancelled_empty_pipeline_does_not_start_a_sync(
    postgres_access: None,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    async with _sync_gap_pool(throwaway_config, database_gate, after_execute=False) as (
        _,
        pool,
        blocked,
        _,
    ):
        async with pool.connection() as interrupted:
            entered = asyncio.Event()

            async def idle_pipeline() -> None:
                async with interrupted.pipeline():
                    entered.set()
                    await asyncio.Future[None]()

            task = asyncio.create_task(idle_pipeline())
            try:
                await asyncio.wait_for(entered.wait(), timeout=2)
                _ = task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(asyncio.shield(task), timeout=2)
                assert interrupted.closed and not blocked.done()
            finally:
                await _close_interrupted_test_query(task, blocked, interrupted)

        assert blocked.cancel()
        async with pool.connection() as fresh:
            assert fresh is not interrupted
            assert await (await fresh.execute("SELECT 1")).fetchone() == (1,)


async def _close_interrupted_test_query(
    task: asyncio.Task[None],
    blocked: asyncio.Future[asyncio.StreamWriter],
    conn: psycopg.AsyncConnection[TupleRow],
) -> None:
    if blocked.done():
        blocked.result().close()
    if not task.done():
        _ = task.cancel()
        with contextlib.suppress(asyncio.CancelledError, psycopg.Error):
            await task
    if not conn.closed:
        await conn.close()


@pytest.mark.parametrize("timer", ["pgbouncer", "postgres"])
async def test_transaction_timeout_releases_backend_waiting_for_sync(
    postgres_access: None,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
    timer: str,
) -> None:
    async with _sync_gap_pool(throwaway_config, database_gate, timer) as (pg_url, pool, blocked, _):
        async with pool.connection() as stalled, asyncio.TaskGroup() as group:
            query = group.create_task(_query_failure(stalled))
            async with asyncio.timeout(1.5):
                _ = await asyncio.shield(blocked)
                backend_pid = await _wait_for_client_read(pg_url)
            try:
                async with asyncio.timeout(5):
                    _ = await asyncio.shield(query)
                    await _wait_for_backend_exit(pg_url, backend_pid)
                assert stalled.closed
            finally:
                blocked.result().close()
        async with pool.connection() as fresh:
            assert await (await fresh.execute("SELECT 1")).fetchone() == (1,)


@pytest.mark.parametrize("explicit_sync", [False, True])
async def test_a_large_bind_finishes_when_the_client_send_buffer_fills(
    postgres_access: None,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
    explicit_sync: bool,
) -> None:
    with (
        throwaway_postgres(
            "CREATE TABLE deployment_state (id integer, min_code_version bigint)",
            config=throwaway_config,
        ) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=1) as pooled,
    ):
        db = Database(_pooled_config(pooled), gate=database_gate)
        async with (
            db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=4) as pool,
            pool.connection() as conn,
        ):
            await _check_large_bind(conn, explicit_sync=explicit_sync)


async def _check_large_bind(
    conn: psycopg.AsyncConnection[TupleRow], *, explicit_sync: bool
) -> None:
    length = 4_000_000

    async def read_payload_length() -> TupleRow | None:
        if explicit_sync:
            async with conn.pipeline() as pipeline:
                cursor = await conn.execute("SELECT octet_length(%s::text)", ("a" * length,))
                await pipeline.sync()
                return await cursor.fetchone()
        cursor = await conn.execute("SELECT octet_length(%s::text)", ("a" * length,))
        return await cursor.fetchone()

    with contextlib.closing(
        socket.fromfd(conn.pgconn.socket, socket.AF_INET, socket.SOCK_STREAM)
    ) as wire:
        wire.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        task = asyncio.create_task(read_payload_length())
        try:
            assert await asyncio.wait_for(asyncio.shield(task), timeout=5) == (length,)
        finally:
            if not task.done():
                wire.shutdown(socket.SHUT_RDWR)
                with contextlib.suppress(psycopg.Error):
                    _ = await task


async def _wait_for_backend_exit(pg_url: str, pid: int) -> None:
    async with await psycopg.AsyncConnection.connect(pg_url, autocommit=True) as observer:
        while True:
            cursor = await observer.execute("SELECT 1 FROM pg_stat_activity WHERE pid = %s", (pid,))
            if await cursor.fetchone() is None:
                return
            await asyncio.sleep(0.01)


async def _query_failure(
    conn: psycopg.AsyncConnection[tuple[object, ...]],
) -> psycopg.OperationalError:
    with pytest.raises(psycopg.OperationalError) as exc:
        _ = await conn.execute("SELECT %s::int", (42,))
    return exc.value
