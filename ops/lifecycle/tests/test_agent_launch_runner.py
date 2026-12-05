from __future__ import annotations

import os
from typing import cast
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import ConnectionPool
from redis.client import PubSub

from base.agents.birth.spawn import create_agent_row
from base.agents.inbox.insert import insert_inbound_message
from base.cluster import inbound_channel
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config import settings
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.events.live.bus import EventBus
from base.packages.plugin_providers import build_model_catalog
from base.paths import meiva_home
from ops import lifecycle
from ops.rpc_schemas import LaunchAgentRequest


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["one goal", None])
async def test_launch_wakes_only_when_birth_has_pending_input(
    database: Database,
    event_bus: EventBus,
    db_conn: psycopg.Connection,
    prompt: str | None,
    *,
    config_authority: ConfigAuthority,
    machine_identity: MachineIdentityReader,
) -> None:
    config: dict[str, object] = {"llm_model": "deepseek-flash", "reasoning_effort": "max"}
    agent_id, birth_config, inbound_id, attempt = create_agent_row(
        database,
        event_bus,
        machine=machine_identity.name(),
        prompt=prompt,
        prompt_source="user" if prompt is not None else None,
        catalog=build_model_catalog(home=meiva_home()),
        authority=config_authority,
        config=config,
    )
    body = LaunchAgentRequest(
        agent_id=agent_id, launch_attempt_id=attempt, config=config, birth_config=birth_config
    )
    pool: ConnectionPool = ConnectionPool(settings.data_plane.db_url, min_size=1, max_size=1)
    with (
        pool,
        event_bus.sync_redis(decode_responses=True) as redis,
        PubSub(redis.connection_pool) as received,
    ):
        received.subscribe(inbound_channel(agent_id, event_bus.channel))
        subscribed = cast(dict[str, object] | None, received.get_message(timeout=2))
        assert subscribed is not None and subscribed["type"] == "subscribe"
        await lifecycle.launch_agent_op(
            database,
            event_bus,
            body,
            pool,
            catalog=build_model_catalog(home=meiva_home()),
            authority=config_authority,
            local_machine=machine_identity.name(),
            environ=os.environ,
        )
        await lifecycle.launch_agent_op(
            database,
            event_bus,
            body,
            pool,
            catalog=build_model_catalog(home=meiva_home()),
            authority=config_authority,
            local_machine=machine_identity.name(),
            environ=os.environ,
        )
        if prompt is None:
            assert received.get_message(timeout=0.1) is None
            inbound_id = insert_inbound_message(
                db_conn, agent_id, "first message", "user", database=database, bus=event_bus
            )
        expected_wakes = ["0", "0"] if prompt is not None else [str(inbound_id)]
        stale = body.model_copy(update={"launch_attempt_id": uuid4()})
        with pytest.raises(ValueError, match="stale or misplaced"):
            await lifecycle.launch_agent_op(
                database,
                event_bus,
                stale,
                pool,
                catalog=build_model_catalog(home=meiva_home()),
                authority=config_authority,
                local_machine=machine_identity.name(),
                environ=os.environ,
            )
        db_conn.execute("UPDATE agents_meta SET machine='later-placement' WHERE id=%s", (agent_id,))
        db_conn.commit()
        with pytest.raises(ValueError, match="stale or misplaced"):
            await lifecycle.launch_agent_op(
                database,
                event_bus,
                body,
                pool,
                catalog=build_model_catalog(home=meiva_home()),
                authority=config_authority,
                local_machine=machine_identity.name(),
                environ=os.environ,
            )
        for expected in expected_wakes:
            wake = cast(dict[str, object] | None, received.get_message(timeout=2))
            assert wake is not None and wake["data"] == expected
        assert received.get_message(timeout=0.1) is None
    assert db_conn.execute(
        "SELECT id, content, status FROM inbound_messages WHERE agent_id=%s", (agent_id,)
    ).fetchall() == [(inbound_id, prompt or "first message", "pending")]
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("idling",)
