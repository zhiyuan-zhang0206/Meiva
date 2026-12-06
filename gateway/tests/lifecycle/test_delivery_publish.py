# meiva:note
# `deliver_chat_inbound`: the durable inbound is committed first, then announced, and a failed
# announcement never undoes or hides it.
#
# Every collaborator is real. A Redis that is down is an address nothing listens on; an error the
# publisher does not absorb is a bus pointed at a malformed Redis URL.

from __future__ import annotations

import asyncio

import psycopg
import pytest
from psycopg.rows import TupleRow
from psycopg_pool import ConnectionPool

from base.agents.inbox.chat_delivery import ChatInboundCommittedError
from base.api_contracts.agent_contract import AgentStatus
from base.clock import SYSTEM_TIMERS
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import settings
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus, EventBusConfig
from base.events.live.tests.fakes import async_redis_factory, sync_redis_factory
from base.events.live.tests.live_capture import snapshots_at_events
from gateway.tests.events.sse_support import refused_redis_url
from gateway.tests.support.live_events.faults import unpublishable_bus
from gateway.tests.support.runner_ops.ops_stub import (
    RunnerOps,
)
from ops.lifecycle.delivery import deliver_chat_inbound, reconcile_chat_delivery


def _sync_pool() -> ConnectionPool[psycopg.Connection[TupleRow]]:
    return ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=2, open=False)


def _seed_agent(conn: psycopg.Connection, status: str, *, machine: str) -> int:
    tid = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id, status, machine) VALUES (%s, %s, %s) "
        "ON CONFLICT (id) DO UPDATE SET status = EXCLUDED.status, machine = EXCLUDED.machine",
        (tid, status, machine),
    )
    conn.commit()
    return tid


def _inbound_kinds(conn: psycopg.Connection, agent_id: int) -> list[tuple[str, int]]:
    rows = conn.execute(
        "SELECT kind, count(*) FROM inbound_messages WHERE agent_id = %s "
        "GROUP BY kind ORDER BY kind",
        (agent_id,),
    ).fetchall()
    conn.commit()
    return [(kind, count) for kind, count in rows]


def _bus(redis_url: str) -> EventBus:
    return EventBus(
        EventBusConfig(redis_url=redis_url, events_channel="delivery-test"),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
    )


# meiva:note
# The gateway's own machine, registered as an agent runner.
@pytest.fixture
def local_home(
    machine_identity: ConfiguredMachineIdentity, gateway_local_runner: RunnerOps
) -> ConfiguredMachineIdentity:
    machine_identity.set(role="agent-runner")
    return machine_identity


# meiva:note
# A Redis that is down is a known transport failure: the delivery is stored and answered, and
# nothing is raised for the announcements that could not be sent.
async def test_deliver_survives_publish_failure(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine=machine_identity.name())

    with _sync_pool() as pool:
        await deliver_chat_inbound(
            pool,
            Database.from_settings(gate=database_gate),
            _bus(refused_redis_url()),
            tid,
            prepare=lambda _c: "hello there",
            refresh_badge=True,
        )

    rows = db_conn.execute("SELECT content FROM inbound_messages WHERE agent_id = %s", (tid,))
    assert rows.fetchall() == [("hello there",)]


# meiva:note
# An error the publisher does not absorb (a bus that cannot even build its client) is not hidden
# after the commit: it surfaces as `ChatInboundCommittedError` carrying the durable receipt. The
# first delivery announces the new inbound; the retry of the same message skips that wake and
# reaches the badge refresh.
@pytest.mark.parametrize("step", ["new_inbound", "badge_of_a_retry"])
async def test_unknown_publish_error_exposes_committed_delivery(
    db_conn: psycopg.Connection,
    event_bus: EventBus,
    database_gate: ProcessDbGate,
    step: str,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine=machine_identity.name())
    db = Database.from_settings(gate=database_gate)
    with _sync_pool() as pool:
        if step == "badge_of_a_retry":
            first = await deliver_chat_inbound(
                pool,
                db,
                event_bus,
                tid,
                prepare=lambda _c: "hi",
                client_message_id="badge-committed",
            )
            assert first.inbound_id is not None
        with pytest.raises(ChatInboundCommittedError, match="committed; post-commit work failed"):
            await deliver_chat_inbound(
                pool,
                db,
                unpublishable_bus(),
                tid,
                prepare=lambda _c: "hi",
                refresh_badge=True,
                client_message_id="badge-committed",
            )
    rows = db_conn.execute("SELECT id, content FROM inbound_messages WHERE agent_id = %s", (tid,))
    stored = rows.fetchall()
    assert [content for _id, content in stored] == ["hi"]


# meiva:note
# A chat for a legacy row is inserted as pending work on a now-idling owner.
async def test_deliver_to_a_legacy_agent_enqueues_chat(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    local_home: MachineIdentityReader,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine=local_home.name())

    with _sync_pool() as pool:
        result = await deliver_chat_inbound(
            pool,
            Database.from_settings(gate=database_gate),
            event_bus,
            tid,
            prepare=lambda _c: "guard me",
        )

    chat = db_conn.execute(
        "SELECT id FROM inbound_messages WHERE agent_id = %s AND kind = 'chat'", (tid,)
    ).fetchone()
    assert chat is not None and result.inbound_id == chat[0]
    assert result.status is AgentStatus.IDLING
    status = db_conn.execute("SELECT status FROM agents_meta WHERE id = %s", (tid,)).fetchone()
    assert status == ("idling",)
    assert _inbound_kinds(db_conn, tid) == [("chat", 1)]


# meiva:note
# A retry of the same client message delivers one chat.
async def test_retried_client_message_uses_one_receipt_for_a_legacy_agent(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    local_home: MachineIdentityReader,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine=local_home.name())

    with _sync_pool() as pool:
        deliveries = [
            await deliver_chat_inbound(
                pool,
                Database.from_settings(gate=database_gate),
                event_bus,
                tid,
                prepare=lambda _c: "wake once",
                client_message_id="client-wake-once",
            )
            for _ in range(2)
        ]

    assert deliveries[0].inbound_id == deliveries[1].inbound_id
    assert _inbound_kinds(db_conn, tid) == [("chat", 1)]


# meiva:note
# A fresh message for an agent on a different home retains the peer's audit identity.
async def test_peer_message_to_a_remote_legacy_agent_records_audit(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine="peer-home")

    with _sync_pool() as pool:
        result = await deliver_chat_inbound(
            pool,
            Database.from_settings(gate=database_gate),
            event_bus,
            tid,
            prepare=lambda _conn: "peer work",
            source="agent:42",
        )

    assert result.status is AgentStatus.IDLING
    assert result.inbound_id is not None
    row = db_conn.execute(
        "SELECT status,kind,source,content FROM inbound_messages WHERE id=%s",
        (result.inbound_id,),
    ).fetchone()
    assert row == ("pending", "chat", "agent:42", "peer work")
    assert db_conn.execute(
        "SELECT status, machine FROM agents_meta WHERE id=%s", (tid,)
    ).fetchone() == ("idling", "peer-home")
    audited = db_conn.execute(
        "SELECT target_agent_id, attributes->>'inbound_id' FROM audit_events "
        "WHERE agent_id=%s AND event_name='send_message'",
        (tid,),
    ).fetchall()
    assert audited == [(42, str(result.inbound_id))]


# meiva:note
# Concurrent deliveries with the same key share a single chat and receipt.
async def test_concurrent_same_key_delivery_has_one_chat_for_a_legacy_agent(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    local_home: MachineIdentityReader,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine=local_home.name())

    with _sync_pool() as pool:
        first, second = await asyncio.gather(
            *(
                deliver_chat_inbound(
                    pool,
                    Database.from_settings(gate=database_gate),
                    event_bus,
                    tid,
                    prepare=lambda _c: "concurrent wake",
                    client_message_id="client-concurrent-wake",
                )
                for _ in range(2)
            )
        )

    assert first.inbound_id == second.inbound_id
    assert _inbound_kinds(db_conn, tid) == [("chat", 1)]


# meiva:note
# The badge hint is published after the delivery commits: a subscriber that reads the database
# the moment the hint arrives, over its own connection, finds the committed change.
async def test_badge_publish_happens_after_commit(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine=machine_identity.name())

    def label_seen_by_a_separate_connection() -> str | None:
        with psycopg.connect(settings.data_plane.db_url) as probe:
            row = probe.execute("SELECT label FROM agents WHERE id = %s", (tid,)).fetchone()
        return None if row is None else row[0]

    def _prepare(conn: psycopg.Connection) -> None:
        conn.execute("UPDATE agents SET label = 'ordering-marker' WHERE id = %s", (tid,))

    with (
        snapshots_at_events(event_bus, label_seen_by_a_separate_connection) as seen,
        _sync_pool() as pool,
    ):
        await deliver_chat_inbound(
            pool,
            Database.from_settings(gate=database_gate),
            event_bus,
            tid,
            prepare=_prepare,
            refresh_badge=True,
        )

    badges = [
        label
        for event, label in seen
        if event["role"] == "agent_updated" and event["agent_id"] == tid
    ]
    assert badges, "the badge hint was never published"
    assert set(badges) == {"ordering-marker"}, (
        "badge publish saw uncommitted state — it ran before the delivery commit"
    )


async def test_delivery_reads_status_after_live_publication(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    redis_url: str,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine="runner")

    class PublishingRedis:
        async def publish(self, _channel: str, _text: str, *, auth_retry: bool) -> int:
            _ = db_conn.execute("UPDATE agents_meta SET status = 'running' WHERE id = %s", (tid,))
            db_conn.commit()
            return 0

    bus = EventBus(
        EventBusConfig(redis_url=redis_url, events_channel="delivery-test"),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
        open_async_redis=async_redis_factory(PublishingRedis),
    )
    with _sync_pool() as pool:
        delivery = await deliver_chat_inbound(
            pool,
            Database.from_settings(gate=database_gate),
            bus,
            tid,
            prepare=lambda _conn: "check response status",
        )

    assert delivery.status is AgentStatus.RUNNING
    assert delivery.inbound_id is not None


async def test_cancelled_caller_can_reconcile_the_committed_chat(
    db_conn: psycopg.Connection,
    database_gate: ProcessDbGate,
    event_bus: EventBus,
) -> None:
    tid = _seed_agent(db_conn, "idling", machine="runner")
    publishing = asyncio.Event()

    class BlockingRedis:
        async def publish(self, _channel: str, _text: str, *, auth_retry: bool) -> int:
            publishing.set()
            await asyncio.Event().wait()
            return 0

    db = Database.from_settings(gate=database_gate)
    paused_bus = EventBus(
        EventBusConfig(redis_url=settings.data_plane.redis_url, events_channel=event_bus.channel),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
        open_async_redis=async_redis_factory(BlockingRedis),
    )
    with _sync_pool() as pool:
        caller = asyncio.create_task(
            deliver_chat_inbound(
                pool,
                db,
                paused_bus,
                tid,
                prepare=lambda _conn: "cancel after commit",
                client_message_id="cancel-committed",
            )
        )
        try:
            await asyncio.wait_for(publishing.wait(), 5)
            row = db_conn.execute(
                "SELECT id FROM inbound_messages WHERE agent_id=%s AND content=%s",
                (tid, "cancel after commit"),
            ).fetchone()
            assert row is not None
        finally:
            _ = caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                _ = await caller

        recovered = await reconcile_chat_delivery(
            pool,
            db,
            event_bus,
            tid,
            client_message_id="cancel-committed",
            content="cancel after commit",
            source="user",
            payload=None,
        )
    assert recovered is not None and recovered.inbound_id == row[0]
    assert _inbound_kinds(db_conn, tid) == [("chat", 1)]


async def test_first_chat_wake_releases_the_writer_connection(
    db_conn: psycopg.Connection,
    event_bus: EventBus,
    database_gate: ProcessDbGate,
    *,
    machine_identity: MachineIdentityReader,
) -> None:
    agent_id = _seed_agent(db_conn, "idling", machine=machine_identity.name())
    pool: ConnectionPool[psycopg.Connection[TupleRow]] = ConnectionPool(
        settings.data_plane.db_url, min_size=1, max_size=1, timeout=1.0, open=False
    )
    wakes: list[str] = []

    class RedisWakeProbe:
        def publish(self, _channel: str, payload: str) -> int:
            with pool.connection() as conn:
                assert conn.execute(
                    "SELECT content FROM inbound_messages WHERE id=%s", (int(payload),)
                ).fetchone() == ("durable before wake",)
            wakes.append(payload)
            return 1

        def close(self) -> None:
            pass

    bus = EventBus(
        EventBusConfig(redis_url=settings.data_plane.redis_url, events_channel=event_bus.channel),
        rng=seeded_rng(),
        timers=SYSTEM_TIMERS,
        open_sync_redis=sync_redis_factory(RedisWakeProbe),
    )
    with pool:
        receipt = await deliver_chat_inbound(
            pool,
            Database.from_settings(gate=database_gate),
            bus,
            agent_id,
            prepare=lambda _conn: "durable before wake",
        )
    assert wakes == [str(receipt.inbound_id)]
