# meiva:note
# The lifecycle entries of `meiva.self` against the real throwaway Postgres and Redis: the
# statements `meiva/self/plans.py` returns are executed on the agent's own database, and the
# wake they send is received on the agent's inbound channel. The statements themselves are
# asserted as values in `test_self_plans.py`; this file only checks that the shell runs them.
# meiva:link meiva/self/README.md

from __future__ import annotations

from typing import Any

import psycopg
import pytest

import meiva
from base.agents.lifecycle import SystemHalt
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.events.live.projection import CompactRequest
from base.events.live.redis_client import open_sync_redis
from base.events.live.tests.rng import seeded_auth_retry
from base.lm.catalog import ModelCatalog
from meiva.tests.fixtures.pin_agent import pin_agent
from meiva.tests.fixtures.sdk import pinned_bus as pinned_bus
from meiva.tests.namespaces.self.redis_view import loose


def _inbound(db_conn: psycopg.Connection[Any], agent_id: int, kind: str) -> list[tuple[Any, ...]]:
    return db_conn.execute(
        "SELECT source, content, payload FROM inbound_messages "
        "WHERE agent_id = %s AND kind = %s ORDER BY id",
        (agent_id, kind),
    ).fetchall()


def _spawned(
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> int:
    agent_id = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    pin_agent(agent_id)
    return agent_id


def test_compact_publishes_the_notice_text_of_its_summary(
    redis_url: str,
    db_conn: psycopg.Connection[Any],
    pinned_bus: EventBus,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    _spawned(model_catalog, config_authority, database_gate, machine_identity)
    listener = open_sync_redis(redis_url, decode_responses=True, auth_retry=seeded_auth_retry())
    subscription = loose(listener).pubsub()
    subscription.subscribe(pinned_bus.channel)
    assert subscription.get_message(timeout=5)["type"] == "subscribe"
    summary = "Requests: (none)\nProgress: done\n"

    with pytest.raises(SystemHalt):
        meiva.self.compact(summary)

    message = subscription.get_message(timeout=5)
    subscription.close()
    listener.close()
    assert message is not None
    request = CompactRequest.model_validate_json(message["data"])
    assert request.role == "compact_request"
    assert request.content == f"[compact requested, {len(summary)} chars]"
    assert "Progress" not in request.content
