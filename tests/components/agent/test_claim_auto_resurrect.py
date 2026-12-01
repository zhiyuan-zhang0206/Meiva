"""A settled legacy lifecycle command leaves the next ordinary wake able to claim chat."""

from dataclasses import replace
from typing import cast
from uuid import uuid4

import psycopg
from langchain_core.messages import AnyMessage, SystemMessage
from langgraph.graph import END
from langgraph.runtime import Runtime
from psycopg_pool import AsyncConnectionPool

from agent.graph import claim_node
from agent.graph.claim.tests.claim_support import insert_inbound_kind, make_runtime, thread_config
from agent.ownership.hosted import admit_hosted_runtime, apply_hosted_lifecycle
from agent.state import AgentState
from base.agents.inbox.insert import insert_inbound_message
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog


async def test_a_settled_legacy_terminate_does_not_swallow_new_chat(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database: Database,
    event_bus: EventBus,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
):
    """A settled prior command, not marker recency, protects the real successor."""

    tid = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    stop = insert_inbound_kind(db_conn, tid, "", "terminate", source="user")
    old = await admit_hosted_runtime(aops_pool, tid, machine_identity.name(), uuid4(), db=database)
    assert old is not None
    assert (
        await claim_node(
            AgentState(messages=[SystemMessage(content="sys")]),
            Runtime(
                context=replace(
                    make_runtime(ops_pool=aops_pool, database_gate=database_gate).context,
                    original_incarnation=old,
                )
            ),
            thread_config(
                tid,
            ),
        )
    ).goto == END

    applied = await apply_hosted_lifecycle(aops_pool, old, resume_turn=False)
    assert applied is not None and applied.kind == "terminate"
    assert db_conn.execute(
        "SELECT status FROM inbound_messages WHERE id=%s", (stop,)
    ).fetchone() == ("done",)
    db_conn.commit()
    insert_inbound_message(
        db_conn, tid, "are you there?", source="user", bus=event_bus, database=database
    )
    successor = await admit_hosted_runtime(
        aops_pool,
        tid,
        machine_identity.name(),
        uuid4(),
        db=database,
    )
    assert successor is not None

    cmd = await claim_node(
        AgentState(messages=[SystemMessage(content="sys")]),
        Runtime(
            context=replace(
                make_runtime(ops_pool=aops_pool, database_gate=database_gate).context,
                original_incarnation=successor,
            )
        ),
        thread_config(tid),
    )

    assert cmd.goto == "before_turn"
    assert cmd.update is not None
    assert cmd.update["halted"] is False
    contents = [str(m.content) for m in cast("list[AnyMessage]", cmd.update["messages"])]
    assert any("are you there?" in c for c in contents)  # chat not swallowed
    assert not any("Termination was accepted" in c for c in contents)
