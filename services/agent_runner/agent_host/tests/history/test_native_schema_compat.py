import asyncio
from collections.abc import Iterator
from typing import Literal
from uuid import uuid4

import psycopg
import pytest

from agent.db import claim_inbound_batch
from agent.ownership.hosted import admit_hosted_runtime, settle_hosted_runtime
from base.cluster.machine.tests.identity import set_machine_identity as set_machine_identity
from base.deploy.schema.tests.migration_support import without_write_lease
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import Cluster
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import cluster as cluster
from services.agent_runner.agent_host.tests.lifecycle.scripted_model import Step


@pytest.fixture
def pre_lease_schema(db_conn: psycopg.Connection) -> Iterator[None]:
    with without_write_lease(db_conn):
        yield


@pytest.mark.parametrize("expanded", [False, True], ids=["pre-lease", "expanded"])
async def test_native_completion_in_both_schemas(
    cluster: Cluster, request: pytest.FixtureRequest, expanded: bool
) -> None:
    if not expanded:
        _ = request.getfixturevalue("pre_lease_schema")
    agent_id, script = cluster.spawn(chat="schema comparison", steps=[Step(text="confirmed")])
    host = await cluster.host()
    try:
        await host.start_turn(agent_id)
        assert script.calls == 1
        assert [row.status for row in cluster.inbound(agent_id, "chat")] == ["done"]
        assert cluster.row(agent_id)[0] == "idling"
        assert not cluster.fatal_marked(agent_id)
        assert any("confirmed" in str(message.content) for message in await host.messages(agent_id))
        assert cluster.conn.execute(
            "SELECT bool_or(metadata ? 'native_checkpoint') FROM checkpoints WHERE thread_id=%s",
            (str(agent_id),),
        ).fetchone() == (expanded,)
    finally:
        await host.close()


@pytest.mark.usefixtures("pre_lease_schema")
@pytest.mark.parametrize("end", ["interrupt", "restart", "terminate", "fatal"])
async def test_pre_lease_native_claim_is_consumed_at_turn_end(
    cluster: Cluster, end: Literal["interrupt", "restart", "terminate", "fatal"]
) -> None:
    agent_id, script = cluster.spawn(
        chat="already delivered", steps=[Step(holds=True, fails=end == "fatal")]
    )
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    try:
        _ = await asyncio.wait_for(script.entered.wait(), 30)
        assert [row.status for row in cluster.inbound(agent_id, "chat")] == ["claimed"]
        if end == "fatal":
            script.release.set()
        else:
            command = cluster.send(agent_id, "", kind=end)
            if end == "restart":
                cluster.let_grace_pass(command)
        await asyncio.wait_for(turn, 30)
        assert script.calls == 1
        assert cluster.row(agent_id)[0] == ("terminated" if end == "terminate" else "idling")
        assert cluster.fatal_marked(agent_id) is (end == "fatal")
        assert cluster.conn.execute(
            "SELECT status, payload->>'consumed_without_execution' "
            "FROM inbound_messages WHERE agent_id=%s AND kind='chat'",
            (agent_id,),
        ).fetchone() == ("done", None if end == "interrupt" else "true")
        if end != "fatal":
            assert [row.status for row in cluster.inbound(agent_id, end)] == ["done"]
        if end == "restart":
            assert [row.status for row in cluster.inbound(agent_id, "system_note")] == ["pending"]
    finally:
        script.release.set()
        await host.close()


@pytest.mark.usefixtures("pre_lease_schema")
async def test_pre_lease_settlement_refuses_replacement_owners_claim(cluster: Cluster) -> None:
    agent_id, _ = cluster.spawn(chat="reserved by replacement")
    machine = cluster.machine.name()
    pool, db = cluster.pool, cluster.database
    original = await admit_hosted_runtime(pool, agent_id, machine, uuid4(), db=db)
    assert original is not None and original.write_lease is None
    assert await settle_hosted_runtime(pool, original, bus=cluster.bus)
    replacement = await admit_hosted_runtime(pool, agent_id, machine, uuid4(), db=db)
    assert replacement is not None and replacement.write_lease is None
    [claimed] = await claim_inbound_batch(pool, agent_id, incarnation=replacement)
    _ = cluster.send(agent_id, "arrived after claim")

    assert not await settle_hosted_runtime(
        pool, original, bus=cluster.bus, legacy_claims="completed"
    )
    reserved, pending = cluster.inbound(agent_id, "chat")
    assert (reserved.id, reserved.status) == (claimed.id, "claimed")
    assert pending.status == "pending"
    assert await settle_hosted_runtime(
        pool, replacement, bus=cluster.bus, legacy_claims="completed"
    )
    assert [row.status for row in cluster.inbound(agent_id, "chat")] == ["done", "pending"]


@pytest.mark.usefixtures("pre_lease_schema")
async def test_pre_lease_manual_compact_reclaims_its_cobatched_chat(cluster: Cluster) -> None:
    agent_id, script = cluster.spawn(
        chat="before compact",
        steps=[
            Step(text="first reply"),
            Step(text="summary"),
            Step(text="context ready"),
            Step(text="second reply"),
        ],
    )
    host = await cluster.host()
    try:
        await host.start_turn(agent_id)
        compact = cluster.send(agent_id, "", kind="compact_request")
        chat = cluster.send(agent_id, "co-batched with compact")
        await host.start_turn(agent_id)
        assert script.calls == 4
        assert [(row.id, row.status) for row in cluster.inbound(agent_id, "compact_request")] == [
            (compact, "done")
        ]
        assert [(row.id, row.status) for row in cluster.inbound(agent_id, "chat")][-1] == (
            chat,
            "done",
        )
        assert all(
            "co-batched with compact" not in str(message.content)
            for history in script.histories[:3]
            for message in history
        )
        assert sum("co-batched with compact" in str(m.content) for m in script.histories[3]) == 1
    finally:
        await host.close()
