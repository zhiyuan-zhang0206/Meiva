from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Callable, Generator
from dataclasses import replace
from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from base.cluster.dataplane.pg_throwaway_base import ThrowawayConfig
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.config import DbConfig, db_config_from_settings
from base.deploy.tests.containers import postgres
from base.deploy.tests.pgbouncer import (
    SECRET,
    admin_console_url,
    pgbouncer_available,
    pgbouncer_in_front,
)
from base.events.live.bus import EventBus
from base.host.exit_codes import hard_exit
from base.sessions.tests.poll_until import poll_until_async
from cli.database import OperatorDatabaseFactory
from tests.path_scoped.cli_tests import operator_database as operator_database

pytestmark = pytest.mark.skipif(
    not pgbouncer_available(), reason="pgbouncer not installed (brew/apt install pgbouncer)"
)


def _pooled_config(pooled: str) -> DbConfig:
    return replace(db_config_from_settings(), db_url=pooled)


def test_scram_client_auth_and_pooled_select(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
        psycopg.connect(pooled, prepare_threshold=None) as conn,
    ):
        row = conn.execute("SELECT 1").fetchone()
        assert row is not None and row[0] == 1


def test_wrong_secret_is_rejected(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
    ):
        bad = pooled.replace(SECRET, "not-the-secret")
        with pytest.raises(psycopg.OperationalError):
            psycopg.connect(bad, prepare_threshold=None, connect_timeout=5)


def test_transaction_pooling_never_prepare(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
        psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as conn,
    ):
        for i in range(50):
            row = conn.execute("SELECT %s::int", (i,)).fetchone()
            assert row is not None and row[0] == i


@contextlib.contextmanager
def _read_only_default_pooler(pg_url: str, pool_size: int = 2) -> Generator[str]:
    with pgbouncer_in_front(pg_url, pool_size=pool_size, read_only_default=True) as pooled:
        with psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as probe:
            row = probe.execute("SHOW default_transaction_read_only").fetchone()
            assert row is not None and str(row[0]) == "on"
        yield pooled


def _direct_writer(pg_url: str) -> psycopg.Connection:
    return psycopg.connect(pg_url, options="-c default_transaction_read_only=off")


def _insert_agent(pg_url: str) -> int:
    with _direct_writer(pg_url) as conn:
        row = conn.execute("INSERT INTO agents DEFAULT VALUES RETURNING id").fetchone()
        assert row is not None
        return int(row[0])


def test_write_transaction_overrides_a_read_only_default_on_connect(
    postgres_access: None,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        _read_only_default_pooler(pg_url, pool_size=1) as pooled,
    ):
        with Database(_pooled_config(pooled), gate=database_gate).write_transaction() as conn:
            conn.execute(
                "INSERT INTO machine_units (machine_name, home) VALUES (%s, '/h1')",
                (machine_identity.name(),),
            )

        with psycopg.connect(pg_url) as verify:
            row = verify.execute("SELECT home FROM machine_units").fetchone()
        assert row is not None and row[0] == "/h1"


def test_schedule_provision_overrides_a_read_only_default(
    postgres_access: None,
    operator_database: OperatorDatabaseFactory,
    *,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from cli.commands.management.schedules import cmd_schedules_provision

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        _read_only_default_pooler(pg_url) as pooled,
    ):
        operator_database.adopt_login(pooled)
        assert cmd_schedules_provision(database_factory=operator_database) == 0

        with psycopg.connect(pg_url) as verify:
            row = verify.execute("SELECT count(*) FROM schedules").fetchone()
        assert row is not None and int(row[0]) > 0


def test_write_transaction_overrides_a_read_only_default_on_pool_borrow(
    database: Database,
    event_bus: EventBus,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from base.db import pool
    from services.upkeep.ttl_reaper.shells import delete_shell_row

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        _read_only_default_pooler(pg_url) as pooled,
    ):
        agent_id = _insert_agent(pg_url)
        with _direct_writer(pg_url) as setup:
            setup.execute(
                "INSERT INTO agent_shell_ttls (agent_id, session_id, expires_at) "
                "VALUES (%s, %s, now())",
                (agent_id, 7),
            )
        db_pool = pool(
            min_size=1,
            max_size=2,
            config=_pooled_config(pooled),
            gate=database_gate,
        )
        try:
            delete_shell_row(db_pool, database, event_bus, agent_id, 7, notice=None)
        finally:
            db_pool.close()

        with psycopg.connect(pg_url) as verify:
            row = verify.execute(
                "SELECT 1 FROM agent_shell_ttls WHERE agent_id = %s AND session_id = %s",
                (agent_id, 7),
            ).fetchone()
        assert row is None


def test_session_touch_overrides_a_read_only_default(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from gateway.http.auth.session_store import touch_session

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        _read_only_default_pooler(pg_url) as pooled,
    ):
        with _direct_writer(pg_url) as setup:
            setup.execute(
                "INSERT INTO web_sessions (id, expires_at) VALUES (%s, now() + interval '1 hour')",
                ("pgbouncer-session-touch",),
            )
        db_pool: ConnectionPool = ConnectionPool(
            pooled,
            min_size=1,
            max_size=2,
            open=True,
            kwargs={"prepare_threshold": None},
        )
        try:
            touch_session(db_pool, "pgbouncer-session-touch")
        finally:
            db_pool.close()

        with psycopg.connect(pg_url) as verify:
            row = verify.execute(
                "SELECT last_seen_at FROM web_sessions WHERE id = %s",
                ("pgbouncer-session-touch",),
            ).fetchone()
        assert row is not None and row[0] is not None


def test_async_write_transaction_overrides_a_read_only_default(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from base.db.transaction import async_write_transaction

    async def write_once(pooled: str) -> None:
        db_pool = AsyncConnectionPool(
            pooled,
            min_size=1,
            max_size=2,
            open=False,
            kwargs={"autocommit": True, "prepare_threshold": None},
        )
        await db_pool.open()
        try:
            async with async_write_transaction(db_pool) as conn:
                await conn.execute(
                    "UPDATE deployment_state SET min_code_version = min_code_version WHERE id = 1"
                )
        finally:
            await db_pool.close()

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        _read_only_default_pooler(pg_url) as pooled,
    ):
        asyncio.run(write_once(pooled))


def test_plain_autocommit_write_still_fails_under_a_read_only_default(
    postgres_access: None,
    database_gate: ProcessDbGate,
    *,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from base.db import connect

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        _read_only_default_pooler(pg_url, pool_size=1) as pooled,
        connect(autocommit=True, config=_pooled_config(pooled), gate=database_gate) as conn,
        pytest.raises(psycopg.errors.ReadOnlySqlTransaction),
    ):
        conn.execute("UPDATE deployment_state SET min_code_version = min_code_version WHERE id = 1")


def test_pooler_isolates_one_clients_read_only_posture_from_another(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=1) as pooled,
        psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as poisoner,
        psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as other,
    ):
        poisoner.execute("SET default_transaction_read_only = on")
        row = other.execute("SHOW default_transaction_read_only").fetchone()
        assert row is not None and str(row[0]) == "off"
        other.execute(
            "UPDATE deployment_state SET min_code_version = min_code_version WHERE id = 1"
        )
        row = poisoner.execute("SHOW default_transaction_read_only").fetchone()
        assert row is not None and str(row[0]) == "on"


def _statement_timeout(conn: psycopg.Connection) -> str:
    row = conn.execute("SHOW statement_timeout").fetchone()
    assert row is not None
    return str(row[0])


def test_connect_query_bounds_pooled_backends_at_birth(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
        psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as conn,
    ):
        assert _statement_timeout(conn) == "1min"


def test_base_connect_applies_statement_timeout_on_pooled_dial(
    postgres_access: None,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
    ):
        import base.db

        with base.db.connect(config=_pooled_config(pooled), gate=database_gate) as conn:
            assert _statement_timeout(conn) == "1min"


def test_base_pool_applies_statement_timeout_on_pooled_dial(
    postgres_access: None,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
    ):
        import base.db

        pool = base.db.pool(
            min_size=1,
            max_size=2,
            config=_pooled_config(pooled),
            gate=database_gate,
        )
        try:
            with pool.connection() as conn:
                assert _statement_timeout(conn) == "1min"
        finally:
            pool.close()


def test_langgraph_saver_setup_and_roundtrip_through_pgbouncer(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from langchain_core.runnables import RunnableConfig
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.postgres import PostgresSaver

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
        PostgresSaver.from_conn_string(pooled) as saver,
    ):
        saver.setup()
        cfg: RunnableConfig = {"configurable": {"thread_id": "pgbouncer-wire", "checkpoint_ns": ""}}
        ckpt = empty_checkpoint()
        saved_cfg = saver.put(cfg, ckpt, {}, {})
        got = saver.get_tuple(saved_cfg)
        assert got is not None
        assert got.checkpoint["id"] == ckpt["id"]


def test_admin_probe_reaches_the_bound_address_only(
    *,
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    import sys

    from base.cluster.dataplane.pooler import admin_reachable

    if sys.platform == "darwin":
        pytest.skip("127.0.0.2 needs an lo0 alias on macOS")
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, listen_addr="127.0.0.2") as pooled,
    ):
        listen_port = int(str(conninfo_to_dict(pooled)["port"]))
        assert admin_reachable(listen_port, SECRET, host="127.0.0.2") is True
        assert admin_reachable(listen_port, SECRET, host="127.0.0.1") is False


_POISON_SQL = ("SET search_path = nowhere", "SET statement_timeout = 0")


def _poison_backend(pooled: str) -> None:
    with psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as polluter:
        for statement in _POISON_SQL:
            polluter.execute(statement)
    with psycopg.connect(pooled, autocommit=True, prepare_threshold=None) as raw:
        row = raw.execute("SHOW search_path").fetchone()
        assert row is not None and str(row[0]) == "nowhere"
        assert _statement_timeout(raw) == "0"


def test_pooled_borrow_scrubs_a_poisoned_backend(
    postgres_access: None,
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    import base.db as base_db

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=1) as pooled,
    ):
        pool = base_db.pool(
            min_size=1,
            max_size=1,
            config=_pooled_config(pooled),
            gate=database_gate,
        )
        try:
            with pool.connection() as conn:
                conn.execute("SELECT 1")
            _poison_backend(pooled)
            with pool.connection() as conn:
                row = conn.execute("SHOW search_path").fetchone()
                assert row is not None and str(row[0]) != "nowhere"
                assert _statement_timeout(conn) == "1min"
                conn.execute(
                    "UPDATE deployment_state SET min_code_version = min_code_version WHERE id = 1"
                )
        finally:
            pool.close()


def test_message_insert_and_schedule_stop_survive_a_poisoned_backend(
    publish_wake: Callable[[int, str], bool],
    *,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    import base.db as base_db
    from base.agents.inbox.chat_delivery import insert_chat_inbound_once
    from gateway.schedules.router import update_blocking

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=1) as pooled,
    ):
        with psycopg.connect(pg_url, autocommit=True) as admin:
            row = admin.execute(
                "INSERT INTO agents (label) VALUES ('poison-probe-agent') RETURNING id"
            ).fetchone()
            assert row is not None
            agent_id: int = row[0]
            row = admin.execute(
                "INSERT INTO schedules "
                "(name, script, command, enabled, machine, trigger_kind, interval_seconds) "
                "VALUES ('poison-probe-schedule', 'print(1)', 'python schedule.py', "
                "true, 'gateway', 'every', 60) "
                "RETURNING id"
            ).fetchone()
            assert row is not None
            schedule_id: int = row[0]
        pool = base_db.pool(
            min_size=1,
            max_size=1,
            config=_pooled_config(pooled),
            gate=database_gate,
        )
        try:
            with pool.connection() as conn:
                conn.execute("SELECT 1")
            _poison_backend(pooled)
            with pool.connection() as conn:
                receipt = insert_chat_inbound_once(
                    conn,
                    agent_id=agent_id,
                    content="poison-probe",
                    source="user",
                    payload=None,
                    client_message_id=None,
                    publish_wake=publish_wake,
                )
                assert receipt.inserted
            row, _enabled_changed = update_blocking(
                pool, schedule_id, {"enabled": False}, None, datetime.now(UTC)
            )
            assert row[4] is False
        finally:
            pool.close()


def test_pooled_dial_names_its_process_and_code_version_and_keeps_the_ceiling(
    postgres_access: None,
    *,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
) -> None:
    from base.telemetry import process_name

    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
    ):
        owner = ProcessDbGate(version=lambda: 4321, process=process_name(), end_process=hard_exit)
        with Database(_pooled_config(pooled), gate=owner).connect() as conn:
            assert _statement_timeout(conn) == "1min"
            with psycopg.connect(admin_console_url(pooled), autocommit=True) as console:
                cursor = console.execute("SHOW CLIENTS")
                columns = [column.name for column in cursor.description or ()]
                names = {row[columns.index("application_name")] for row in cursor.fetchall()}
    assert f"meiva:{process_name()}:v4321" in names


@contextlib.contextmanager
def _two_backend_transactions(
    pooled: str,
) -> Generator[tuple[int, int, Callable[[], None]], None, None]:
    with (
        psycopg.connect(pooled, autocommit=True) as first,
        psycopg.connect(pooled, autocommit=True) as second,
    ):
        _ = first.execute("BEGIN")
        a = _backend_id(first)
        _ = second.execute("BEGIN")
        b = _backend_id(second)
        for statement in _POISON_SQL:
            _ = second.execute(statement)
        _ = second.execute("COMMIT")
        _ = second.execute("BEGIN")
        assert a != b and _backend_id(second) == b
        _ = first.execute("COMMIT")

        def send_work_to_other_backend() -> None:
            _ = first.execute("BEGIN")
            assert _backend_id(first) == a
            _ = second.execute("COMMIT")

        yield a, b, send_work_to_other_backend


def _backend_id(conn: psycopg.Connection) -> int:
    row = conn.execute("SELECT pg_backend_pid()").fetchone()
    assert row is not None and type(row[0]) is int
    return row[0]


_WORK_SETTINGS = (
    "SELECT pg_backend_pid(), current_setting('search_path'), current_setting('statement_timeout')"
)


def test_sync_work_restores_settings_on_the_backend_used_for_the_transaction(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=2) as pooled,
        _two_backend_transactions(pooled) as (first, second, use_second),
    ):
        db = Database(replace(_pooled_config(pooled), pgbouncer_enabled=True), gate=database_gate)
        with db.connect(autocommit=True) as conn:
            assert _backend_id(conn) == first
            use_second()
            row = conn.execute(
                "/* ordinary read /* with a nested comment */ */ " + _WORK_SETTINGS
            ).fetchone()
            assert row == (second, '"$user", public', "1min")
        with db.connect() as conn:
            _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            row = conn.execute(_WORK_SETTINGS).fetchone()
            assert row == (second, '"$user", public', "1min")
            assert conn.execute("SHOW transaction_isolation").fetchone() == ("repeatable read",)


def test_pooled_literal_begin_stays_open_until_rollback(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
    ):
        db = Database(replace(_pooled_config(pooled), pgbouncer_enabled=True), gate=database_gate)
        with db.connect(autocommit=True) as conn:
            _ = conn.execute(
                "/* caller /* nesting */ comment */ bEgiN ISOLATION LEVEL REPEATABLE READ"
            )
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.INTRANS
            assert conn.execute("SHOW transaction_isolation").fetchone() == ("repeatable read",)
            _ = conn.execute("CREATE TABLE public.literal_begin_work (value int)")
            _ = conn.execute("SAVEPOINT keep_create")
            _ = conn.execute("INSERT INTO public.literal_begin_work VALUES (42)")
            _ = conn.execute("ROLLBACK TO keep_create")
            assert conn.execute("SELECT count(*) FROM public.literal_begin_work").fetchone() == (0,)
            _ = conn.execute("ROLLBACK")
            assert conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
            exists = conn.execute("SELECT to_regclass('public.literal_begin_work')").fetchone()
            assert exists == (None,)


async def test_async_pool_protects_work_and_preserves_pipeline_sync_boundaries(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url, pool_size=2) as pooled,
        _two_backend_transactions(pooled) as (first, second, use_second),
    ):
        db = Database(replace(_pooled_config(pooled), pgbouncer_enabled=True), gate=database_gate)
        notices: list[psycopg.errors.Diagnostic] = []
        async with (
            db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=5) as pool,
            pool.connection() as conn,
        ):
            conn.add_notice_handler(notices.append)
            original = await (await conn.execute(_WORK_SETTINGS)).fetchone()
            assert original == (first, '"$user", public', "1min")
            use_second()
            assert await (await conn.execute(_WORK_SETTINGS)).fetchone() == (
                second,
                '"$user", public',
                "1min",
            )
            written = await conn.execute(
                "UPDATE schema_migrations SET name=name WHERE name=(SELECT min(name) FROM schema_migrations) "
                "RETURNING pg_backend_pid(), current_setting('search_path'), current_setting('statement_timeout')"
            )
            assert await written.fetchone() == (second, '"$user", public', "1min")
            async with conn.transaction():
                _ = await conn.execute("SET LOCAL statement_timeout = '2s'")
                assert await (await conn.execute(_WORK_SETTINGS)).fetchone() == (
                    second,
                    '"$user", public',
                    "2s",
                )
            async with conn.pipeline() as pipeline:
                for _ in range(2):
                    result = await conn.execute(_WORK_SETTINGS)
                    await pipeline.sync()
                    assert await result.fetchone() == (second, '"$user", public', "1min")
        assert [n for n in notices if n.sqlstate == "25P01"] == []


async def test_cancelled_autocommit_work_leaves_the_pool_usable(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
        psycopg.connect(pg_url, autocommit=True) as observer,
    ):
        db = Database(replace(_pooled_config(pooled), pgbouncer_enabled=True), gate=database_gate)
        async with db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=5) as pool:
            async with pool.connection() as conn:
                task = asyncio.create_task(
                    conn.execute("SELECT pg_sleep(30) /* work_policy_cancel */")
                )
                try:
                    await poll_until_async(
                        lambda: (
                            observer.execute(
                                "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE state='active' AND query=%s)",
                                ("SELECT pg_sleep(30) /* work_policy_cancel */",),
                            ).fetchone()
                            == (True,)
                        ),
                        timeout=4,
                        what="guarded query active",
                    )
                finally:
                    _ = task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        _ = await asyncio.wait_for(task, 4)
                assert (
                    conn.closed or conn.info.transaction_status == psycopg.pq.TransactionStatus.IDLE
                )
            async with pool.connection() as conn:
                assert await (await conn.execute("SELECT 1")).fetchone() == (1,)


async def _insert_first(conn: psycopg.AsyncConnection[TupleRow], entered: asyncio.Event) -> None:
    entered.set()
    _ = await conn.execute("INSERT INTO pipeline_owner_probe VALUES (1)")


async def _insert_duplicate(
    conn: psycopg.AsyncConnection[TupleRow], entered: asyncio.Event
) -> None:
    async with conn.cursor() as cursor:
        entered.set()
        await cursor.executemany("INSERT INTO pipeline_owner_probe VALUES (%s)", [(99,)])


async def test_concurrent_pool_writes_keep_separate_syncs_and_error_owners(
    postgres_access: None,
    machine_identity: MachineIdentityReader,
    throwaway_config: ThrowawayConfig,
    database_gate: ProcessDbGate,
) -> None:
    with (
        postgres(config=throwaway_config, machine_name=machine_identity.name) as pg_url,
        pgbouncer_in_front(pg_url) as pooled,
    ):
        db = Database(replace(_pooled_config(pooled), pgbouncer_enabled=True), gate=database_gate)
        async with (
            db.async_pool(AsyncConnectionPool, min_size=0, max_size=1, timeout=5) as pool,
            pool.connection() as conn,
        ):
            _ = await conn.execute("CREATE TABLE pipeline_owner_probe (id int PRIMARY KEY)")
            _ = await conn.execute("INSERT INTO pipeline_owner_probe VALUES (99)")
            first_entered, second_entered = asyncio.Event(), asyncio.Event()
            async with conn.lock:
                first = asyncio.create_task(_insert_first(conn, first_entered))
                await asyncio.wait_for(first_entered.wait(), timeout=5)
                second = asyncio.create_task(_insert_duplicate(conn, second_entered))
                await asyncio.wait_for(second_entered.wait(), timeout=5)
            await first
            with pytest.raises(psycopg.errors.UniqueViolation):
                await second
            rows = await conn.execute("SELECT id FROM pipeline_owner_probe ORDER BY id")
            assert await rows.fetchall() == [(1,), (99,)]
