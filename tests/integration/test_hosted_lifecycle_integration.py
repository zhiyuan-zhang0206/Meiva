import asyncio
from datetime import timedelta
from pathlib import Path

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import (
    apply_hosted_lifecycle,
    settle_hosted_runtime,
)
from agent.ownership.tests.ownership_support import admit_owner, agent_row, insert_lifecycle_command
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import (
    NativeInterruptTarget,
)
from gateway.tests.auth.gateway_tests import gateway_local_runner as gateway_local_runner
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import Cluster
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import cluster as cluster
from services.agent_runner.agent_host.tests.lifecycle.scripted_model import Step


def _hold(mark: Path, release: Path) -> str:
    return (
        f"pathlib.Path({str(mark)!r}).touch()\n"
        f"release = pathlib.Path({str(release)!r})\n"
        "while not release.exists():\n"
        "    time.sleep(0.05)\n"
    )


async def _wait_for(path: Path) -> None:
    async with asyncio.timeout(20):
        while not path.exists():
            await asyncio.sleep(0.02)


async def _user_interrupt(client: httpx.Client, agent_id: int) -> None:
    response = await asyncio.to_thread(
        client.post, f"/api/agents/{agent_id}/interrupt", json={"source": "user"}
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "interrupted"}


@pytest.mark.parametrize("release", ["idle", "restart"])
async def test_native_release_marks_only_stops_for_the_departing_admission(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    database_gate: ProcessDbGate,
    gateway_client: httpx.Client,
    event_bus: EventBus,
    release: str,
) -> None:
    agent_id = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    await _user_interrupt(gateway_client, agent_id)
    current = db_conn.execute(
        "SELECT id,payload->'native_stop_target' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='interrupt'",
        (agent_id,),
    ).fetchone()
    assert current is not None
    target = NativeInterruptTarget.model_validate(current[1])
    stale = NativeInterruptTarget(
        lease_id=target.lease_id,
        generation=target.generation,
        admission_at=target.admission_at - timedelta(microseconds=1),
    )
    db_conn.execute(
        "INSERT INTO inbound_messages (agent_id,kind,source,content,payload) "
        "VALUES (%s,'interrupt','user','',%s)",
        (agent_id, Jsonb({"native_stop_target": stale.model_dump(mode="json")})),
    )
    db_conn.commit()
    if release == "idle":
        assert await settle_hosted_runtime(aops_pool, owner, bus=event_bus)
    elif release == "restart":
        restart = insert_lifecycle_command(db_conn, agent_id, "restart")
        await claim_inbound_batch(aops_pool, agent_id, incarnation=owner)
        applied = await apply_hosted_lifecycle(
            aops_pool, owner, resume_turn=False, command_id=restart
        )
        assert applied is not None and applied.kind == "restart"
    assert db_conn.execute(
        "SELECT status,payload->>'native_stop_result' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='interrupt' ORDER BY id",
        (agent_id,),
    ).fetchall() == [("done", "target_gone" if release == "idle" else "fenced"), ("pending", None)]


@pytest.mark.usefixtures("exec_data_plane", "gateway_local_runner")
async def test_gateway_self_restart_waits_for_the_native_turn_to_end(
    cluster: Cluster, tmp_path: Path, gateway_client: httpx.Client
) -> None:
    entered, release = tmp_path / "turn-entered", tmp_path / "release-turn"
    agent_id, model = cluster.spawn(
        chat="Run",
        steps=[
            Step(code="import pathlib, time\n" + _hold(entered, release)),
            Step(text="Finished"),
        ],
    )
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    try:
        await _wait_for(entered)
        response = await asyncio.to_thread(
            gateway_client.post,
            f"/api/agents/{agent_id}/restart",
            json={
                "source": f"agent:{agent_id}",
                "message": "turn boundary",
                "at_turn_end": True,
                "config_overlay": {"exec_timeout_seconds": 42},
            },
        )
        assert response.json() == {"status": "enqueued"}
        [restart] = cluster.inbound(agent_id, "restart")
        assert (restart.source, restart.status) == ("self", "pending")
        assert not turn.done()
        release.touch()
        await asyncio.wait_for(turn, 20)
        assert model.calls == 1
        [restart] = cluster.inbound(agent_id, "restart")
        assert restart.status == "done"
        assert cluster.conn.execute(
            "SELECT config_overlay->>'exec_timeout_seconds' FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone() == ("42",)
    finally:
        release.touch()
        _ = await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 20)
        await host.close()
