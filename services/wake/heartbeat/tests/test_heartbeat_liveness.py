from __future__ import annotations

import asyncio

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.tests.ownership_support import admit_owner, agent_row
from agent.runtime.external.harness_inbox import reserve_head_batch
from base.agents.context import MeivaContext
from base.agents.observation.snapshot import select_one
from base.agents.tests.units import spawn_agent
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.tests.live_capture import snapshots_at_events
from base.lm.catalog import ModelCatalog
from services.wake.heartbeat.liveness import (
    OFFLINE_AFTER_FAILURES,
    LivenessConfig,
    merge_liveness,
    run_liveness_pass,
)
from services.wake.heartbeat.tests.machine_probe_setup import (
    MACHINE,
    FakeProbe,
    pool,
    register_machine,
)


def _set_machine_probe(db: psycopg.Connection, name: str, *, online: bool, failures: int) -> None:
    with db.cursor() as cur:
        cur.execute(
            "INSERT INTO machine_probe (machine_name, online, consecutive_failures, last_probe_at) "
            "VALUES (%s, %s, %s, now()) "
            "ON CONFLICT (machine_name) DO UPDATE SET "
            "  online = EXCLUDED.online, "
            "  consecutive_failures = EXCLUDED.consecutive_failures, "
            "  last_probe_at = now()",
            (name, online, failures),
        )
    db.commit()


def _consecutive_failures(db: psycopg.Connection, name: str) -> int:
    with db.cursor() as cur:
        cur.execute(
            "SELECT consecutive_failures FROM machine_probe WHERE machine_name = %s", (name,)
        )
        row = cur.fetchone()
    assert row is not None
    return row[0]


def _make_agent(
    db: psycopg.Connection,
    *,
    status: str = "idling",
    machine: str = MACHINE,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    local_machine: MachineIdentityReader,
) -> int:
    aid = spawn_agent(
        spawner="user",
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=local_machine,
    )
    with db.cursor() as cur:
        cur.execute(
            "UPDATE agents_meta SET status = %s, machine = %s WHERE id = %s",
            (status, machine, aid),
        )
    db.commit()
    return aid


def _state(db: psycopg.Connection, agent_id: int) -> tuple[str, object]:
    with db.cursor() as cur:
        cur.execute(
            "SELECT liveness_state, last_probe_at FROM agents_meta WHERE id = %s",
            (agent_id,),
        )
        row = cur.fetchone()
        assert row is not None
        return (row[0], row[1])


async def test_liveness_skips_a_busy_owner_without_blocking_other_inbox_writers(
    db_url: str,
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
) -> None:
    register_machine(db_conn)
    _set_machine_probe(db_conn, MACHINE, online=False, failures=OFFLINE_AFTER_FAILURES)
    native, busy, external = (agent_row(db_conn) for _ in range(3))
    _ = db_conn.execute(
        "UPDATE agents_meta SET machine=%s WHERE id=ANY(%s)", (MACHINE, [native, busy, external])
    )
    _ = db_conn.execute("UPDATE agents_meta SET harness='claude_code' WHERE id=%s", (external,))
    db_conn.commit()
    native_owner = await admit_owner(aops_pool, native, database_gate, machine=MACHINE)
    external_owner = await admit_owner(aops_pool, external, database_gate, machine=MACHINE)
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content) VALUES "
        "(%s,'chat','user','native claim'), (%s,'chat','user','external reservation')",
        (native, external),
    )
    db_conn.commit()
    aops_pool.timeout = 0.25
    ctx = MeivaContext(ops_pool=aops_pool, original_incarnation=external_owner)

    with ConnectionPool[psycopg.Connection](
        db_url, kwargs={"options": "-c lock_timeout=250ms"}, open=True
    ) as heartbeat:
        with db_conn.transaction():
            _ = db_conn.execute("SELECT id FROM agents_meta WHERE id=%s FOR UPDATE", (busy,))
            assert sorted(await asyncio.to_thread(merge_liveness, heartbeat)) == [native, external]
            assert _state(db_conn, busy) == ("unknown", None)
            [claimed] = await claim_inbound_batch(aops_pool, native, incarnation=native_owner)
            [reserved] = await reserve_head_batch(ctx, external, direct=True)
            assert claimed.content == "native claim"
            assert reserved.content == "external reservation"
        assert merge_liveness(heartbeat) == [busy]
        assert _state(db_conn, busy)[0] == "offline"


class TestLivenessPass:
    @pytest.mark.usefixtures(pool.__name__)
    def test_host_verdict_is_retained_and_cleared_on_probe_failure(
        self, db_conn: psycopg.Connection, pool: ConnectionPool, *, database_gate: ProcessDbGate
    ) -> None:
        register_machine(db_conn)

        async def host_down(_target_machine: str = "", **_kwargs: object) -> dict[str, object]:
            return {
                "machine_name": MACHINE,
                "serve_gateway": False,
                "serve_agent_runner": True,
                "paused": False,
                "agent_host_online": False,
            }

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=host_down,
                config=LivenessConfig(8.0),
            )
        )
        row = db_conn.execute(
            "SELECT online,agent_host_online FROM machine_probe WHERE machine_name=%s", (MACHINE,)
        ).fetchone()
        assert row == (True, False)

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: False}),
                config=LivenessConfig(8.0),
            )
        )
        row = db_conn.execute(
            "SELECT online,agent_host_online FROM machine_probe WHERE machine_name=%s", (MACHINE,)
        ).fetchone()
        assert row == (False, None)

    @pytest.mark.usefixtures(pool.__name__)
    def test_missing_probe_never_fabricates_online_or_observation_time(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        merge_liveness(pool)
        assert _state(db_conn, aid) == ("unknown", None)

    @pytest.mark.usefixtures(pool.__name__)
    def test_merge_retains_actual_probe_time(
        self,
        redis_url: str,
        db_conn: psycopg.Connection,
        pool: ConnectionPool,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        _set_machine_probe(db_conn, MACHINE, online=True, failures=0)
        with db_conn.cursor() as cur:
            cur.execute(
                "UPDATE machine_probe SET last_probe_at=now()-interval '10 minutes' WHERE machine_name=%s RETURNING last_probe_at",
                (MACHINE,),
            )
            row = cur.fetchone()
            assert row is not None
            observed = row[0]
        db_conn.commit()
        merge_liveness(pool)
        assert _state(db_conn, aid)[1] == observed
        latest = db_conn.execute(
            "UPDATE machine_probe SET last_probe_at=now() "
            "WHERE machine_name=%s RETURNING last_probe_at",
            (MACHINE,),
        ).fetchone()
        assert latest is not None
        db_conn.commit()
        assert merge_liveness(pool) == []
        assert _state(db_conn, aid) == ("online", observed)
        detail = select_one(db_conn, aid, catalog=model_catalog)
        assert detail is not None and detail.last_probe_at == latest[0]

    @pytest.mark.usefixtures(pool.__name__)
    def test_probe_timeout_comes_from_config(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        seen: dict[str, object] = {}

        class RecordingProbe(FakeProbe):
            async def __call__(self, target_machine: str, **kwargs: object) -> dict[str, object]:
                seen["timeout_s"] = kwargs.get("timeout_s")
                return await super().__call__(target_machine, **kwargs)

        import asyncio

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=RecordingProbe({MACHINE: True}),
                config=LivenessConfig(12.0),
            )
        )
        assert seen["timeout_s"] == 12.0
        assert _state(db_conn, aid)[0] == "online"

    @pytest.mark.usefixtures(pool.__name__)
    def test_live_idling_stays_online(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: True}),
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "online"

    @pytest.mark.usefixtures(pool.__name__)
    def test_machine_offline_marks_every_agent_offline(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        _set_machine_probe(db_conn, MACHINE, online=False, failures=OFFLINE_AFTER_FAILURES)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        aid2 = _make_agent(
            db_conn,
            status="running",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        merge_liveness(pool)
        assert _state(db_conn, aid)[0] == "offline"
        assert _state(db_conn, aid2)[0] == "offline"

    @pytest.mark.usefixtures(pool.__name__)
    def test_single_probe_failure_is_not_offline(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        _set_machine_probe(db_conn, MACHINE, online=False, failures=1)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        merge_liveness(pool)
        assert _state(db_conn, aid)[0] == "online"

    @pytest.mark.usefixtures(pool.__name__)
    def test_probe_failures_accumulate_and_reset(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )

        fail = FakeProbe({MACHINE: False})
        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=fail,
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "online"
        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=fail,
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "offline"
        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: True}),
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "online"

    @pytest.mark.usefixtures(pool.__name__)
    def test_probe_failures_count_up_and_success_resets(
        self, pool: ConnectionPool, db_conn: psycopg.Connection, *, database_gate: ProcessDbGate
    ) -> None:
        register_machine(db_conn)

        fail = FakeProbe({MACHINE: False})
        for expected in (1, 2, 3):
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                    probe=fail,
                    config=LivenessConfig(8.0),
                )
            )
            assert _consecutive_failures(db_conn, MACHINE) == expected

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: True}),
                config=LivenessConfig(8.0),
            )
        )
        assert _consecutive_failures(db_conn, MACHINE) == 0

    @pytest.mark.usefixtures(pool.__name__)
    def test_pass_announces_only_liveness_edges(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        bus = EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS)
        with snapshots_at_events(bus, lambda: str(_state(db_conn, aid)[0])) as seen:
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    bus,
                    probe=FakeProbe({MACHINE: True}),
                    config=LivenessConfig(8.0),
                )
            )
        assert seen == []

        with snapshots_at_events(bus, lambda: str(_state(db_conn, aid)[0])) as seen:
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    bus,
                    probe=FakeProbe({MACHINE: True}),
                    config=LivenessConfig(8.0),
                )
            )
        assert seen == []

        fail = FakeProbe({MACHINE: False})
        with snapshots_at_events(bus, lambda: str(_state(db_conn, aid)[0])) as seen:
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    bus,
                    probe=fail,
                    config=LivenessConfig(8.0),
                )
            )
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    bus,
                    probe=fail,
                    config=LivenessConfig(8.0),
                )
            )
        assert [(e["agent_id"], s) for e, s in seen] == [(aid, "offline")]

        with snapshots_at_events(bus, lambda: str(_state(db_conn, aid)[0])) as seen:
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    bus,
                    probe=fail,
                    config=LivenessConfig(8.0),
                )
            )
        assert seen == []

        with snapshots_at_events(bus, lambda: str(_state(db_conn, aid)[0])) as seen:
            asyncio.run(
                run_liveness_pass(
                    Database.from_settings(gate=database_gate),
                    pool,
                    bus,
                    probe=FakeProbe({MACHINE: True}),
                    config=LivenessConfig(8.0),
                )
            )
        assert [(e["agent_id"], s) for e, s in seen] == [(aid, "online")]

    @pytest.mark.usefixtures(pool.__name__)
    def test_never_admitted_idling_follows_the_machine_probe(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: True}),
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "online"

    @pytest.mark.usefixtures(pool.__name__)
    def test_hidden_idling_agents_receive_liveness(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )
        with db_conn.cursor() as cur:
            _ = cur.execute(
                "UPDATE agents_meta SET display_to_user = FALSE, liveness_state = 'unknown' WHERE id = %s",
                (aid,),
            )
        db_conn.commit()

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: True}),
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "online"

    @pytest.mark.usefixtures(pool.__name__)
    def test_unregistered_machine_stays_unknown(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        aid = _make_agent(
            db_conn,
            status="idling",
            machine="ghost-host",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )

        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({}),
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "unknown"

    @pytest.mark.usefixtures(pool.__name__)
    def test_merge_is_offline_recovery_ready(
        self,
        redis_url: str,
        pool: ConnectionPool,
        db_conn: psycopg.Connection,
        *,
        model_catalog: ModelCatalog,
        config_authority: ConfigAuthority,
        database_gate: ProcessDbGate,
        machine_identity: MachineIdentityReader,
    ) -> None:
        register_machine(db_conn)
        aid = _make_agent(
            db_conn,
            status="idling",
            model_catalog=model_catalog,
            config_authority=config_authority,
            database_gate=database_gate,
            local_machine=machine_identity,
        )

        fail = FakeProbe({MACHINE: False})
        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=fail,
                config=LivenessConfig(8.0),
            )
        )
        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=fail,
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "offline"
        asyncio.run(
            run_liveness_pass(
                Database.from_settings(gate=database_gate),
                pool,
                EventBus.from_settings(rng=seeded_rng(), timers=SYSTEM_TIMERS),
                probe=FakeProbe({MACHINE: True}),
                config=LivenessConfig(8.0),
            )
        )
        assert _state(db_conn, aid)[0] == "online"
