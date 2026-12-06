import json
from collections.abc import AsyncGenerator, Iterator
from typing import cast
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool
from redis.asyncio.client import PubSub

from agent.ownership.hosted import admit_hosted_runtime
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.db.tests.identity_rows import create_agent
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION
from base.events.live.bus import EventBus
from base.events.tests.async_pubsub_view import async_messages
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.runtime_incarnation import RuntimeIncarnation


# meiva:note
# A bus whose publication raises `failure`: a programming defect, which a real Redis cannot
# produce (it recovers every transport failure itself).
class _PublicationDefectBus:
    def __init__(self, failure: BaseException) -> None:
        self.failure = failure

    async def publish_best_effort(
        self, payload: str, *, channel: str | None = None, context: str = ""
    ) -> int | None:
        raise self.failure


# meiva:note
# Constructor entry for `_PublicationDefectBus` typed as `EventBus` so tests pass a failing bus
# without subclassing `EventBus`.
def PublicationDefectBus(failure: BaseException) -> EventBus:  # noqa: N802
    return cast(EventBus, _PublicationDefectBus(failure))


@pytest.fixture
def legacy_stream_admission(db_conn: psycopg.Connection) -> Iterator[None]:
    row = db_conn.execute(
        "DELETE FROM schema_migrations WHERE name=%s RETURNING applied_at",
        (RUNTIME_STREAM_ADMISSION,),
    ).fetchone()
    db_conn.commit()
    try:
        yield
    finally:
        db_conn.rollback()
        if row is not None:
            _ = db_conn.execute(
                "INSERT INTO schema_migrations (name, applied_at) VALUES (%s, %s)",
                (RUNTIME_STREAM_ADMISSION, row[0]),
            )
            db_conn.commit()


def agent_row(conn: psycopg.Connection) -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta (id,status,machine) VALUES (%s,'idling','claim-test') "
        "ON CONFLICT (id) DO UPDATE SET status='idling',machine='claim-test'",
        (agent_id,),
    )
    conn.commit()
    return agent_id


def insert(conn: psycopg.Connection, agent_id: int) -> int:
    row: tuple[object, ...] | None = conn.execute(
        "INSERT INTO inbound_messages (agent_id, content, kind, source) "
        "VALUES (%s, 'durable', 'chat', 'user') RETURNING id",
        (agent_id,),
    ).fetchone()
    conn.commit()
    assert row is not None
    inserted = row[0]
    if not isinstance(inserted, int):
        raise TypeError("the inserted inbound row returned no integer id")
    return inserted


def insert_lifecycle_command(
    conn: psycopg.Connection, agent_id: int, kind: str, payload: dict[str, object] | None = None
) -> int:
    row: tuple[object, ...] | None = conn.execute(
        "INSERT INTO inbound_messages(agent_id,content,kind,source,payload) "
        "VALUES (%s,'',%s,'user',%s) RETURNING id",
        (agent_id, kind, Jsonb(payload) if payload is not None else None),
    ).fetchone()
    conn.commit()
    assert row is not None
    command = row[0]
    if not isinstance(command, int):
        raise TypeError("the inserted lifecycle command returned no integer id")
    return command


async def admit_owner(
    pool: AsyncConnectionPool,
    agent_id: int,
    database_gate: ProcessDbGate,
    *,
    machine: str = "claim-test",
) -> RuntimeIncarnation:
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "INSERT INTO inbound_messages (agent_id, content, kind, source, status) "
                "VALUES (%s, 'Admission fixture', 'chat', 'user', 'claimed') RETURNING id",
                (agent_id,),
            )
        ).fetchone()
    assert row is not None
    try:
        owner = await admit_hosted_runtime(
            pool,
            agent_id,
            machine,
            uuid4(),
            db=Database.from_settings(gate=database_gate),
        )
        assert owner is not None
        return owner
    finally:
        async with pool.connection() as conn:
            _ = await conn.execute("DELETE FROM inbound_messages WHERE id=%s", (row[0],))


# meiva:note
# A real subscriber on the event bus's channel: the hints a test's code published, read back
# from Redis instead of from a recording double.
class BusTap:
    def __init__(self, subscription: PubSub) -> None:
        self._subscription = subscription

    async def agent_updated_ids(self) -> list[int]:
        # meiva:note
        # The agent ids of the change hints that arrived since the previous call, in arrival
        # order. The redis stubs leave `get_message` untyped.
        ids: list[int] = []
        while True:
            message = await async_messages(self._subscription).get_message(
                ignore_subscribe_messages=True, timeout=0.3
            )
            if message is None:
                return ids
            read = object_of(json.loads, str(message["data"]))
            if not is_object_dict(read):
                raise TypeError("an agent_updated hint is not a JSON object")
            if read["role"] != "agent_updated":
                continue
            hinted = read["agent_id"]
            if not isinstance(hinted, int) or isinstance(hinted, bool):
                raise TypeError(f"an agent_updated hint carried {hinted!r}, not an agent id")
            ids.append(hinted)


# meiva:note
# The tap subscribes before the test publishes anything. The redis stubs leave `pubsub`
# and `get_message` untyped.
@pytest_asyncio.fixture
async def bus_tap(event_bus: EventBus) -> AsyncGenerator[BusTap]:
    client = event_bus.open_async_redis()
    async with client.pubsub() as subscription:  # pyright: ignore[reportUnknownMemberType]
        await subscription.subscribe(event_bus.channel)
        await subscription.get_message(timeout=1.0)
        yield BusTap(subscription)
    await client.aclose()
