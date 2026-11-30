import asyncio
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import httpx
import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool, ConnectionPool

from agent.db import claim_inbound_batch
from agent.ownership.hosted import (
    admit_hosted_runtime,
    apply_hosted_lifecycle,
    settle_hosted_runtime,
)
from agent.ownership.tests.ownership_support import admit_owner, agent_row, insert_lifecycle_command
from base.config import settings
from base.db import PG_KEEPALIVE_KWARGS, Database
from base.db.code_version_gate import ProcessDbGate
from base.events.live.bus import EventBus
from base.native_process.runtime_incarnation import (
    InterruptReason,
    NativeInterruptTarget,
    StopRequest,
)
from ops.lifecycle.termination import force_terminate_transaction
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import Cluster, Host, Inbound
from services.agent_runner.agent_host.tests.lifecycle.restart_cluster import cluster as cluster
from services.agent_runner.agent_host.tests.lifecycle.scripted_model import Step


@pytest.mark.parametrize("executed", [False, True])
async def test_hosted_force_cannot_be_undone_by_prior_restart(
    db_conn: psycopg.Connection,
    aops_pool: AsyncConnectionPool,
    executed: bool,
    database: Database,
    event_bus: EventBus,
    *,
    database_gate: ProcessDbGate,
) -> None:
    agent_id = agent_row(db_conn)
    owner = await admit_owner(aops_pool, agent_id, database_gate=database_gate)
    first = insert_lifecycle_command(db_conn, agent_id, "restart")
    await claim_inbound_batch(aops_pool, agent_id, incarnation=owner)
    if executed:
        applied = await apply_hosted_lifecycle(aops_pool, owner, resume_turn=False)
        assert applied is not None and applied.kind == "restart"
    with ConnectionPool[psycopg.Connection](
        settings.data_plane.db_url, min_size=1, max_size=1, kwargs={**PG_KEEPALIVE_KWARGS}
    ) as pool:
        _, force, _cutoff = await asyncio.to_thread(
            force_terminate_transaction, agent_id, pool, source="user"
        )
    later = insert_lifecycle_command(db_conn, agent_id, "restart")
    assert await apply_hosted_lifecycle(aops_pool, owner, resume_turn=False) is None
    assert (
        await admit_hosted_runtime(aops_pool, agent_id, "claim-test", uuid4(), db=database) is None
    )
    assert db_conn.execute(
        "SELECT status,payload->'lifecycle_result'->>'reason' FROM inbound_messages WHERE id=%s",
        (first,),
    ).fetchone() == ("done", None if executed else "force_terminate")
    assert db_conn.execute(
        "SELECT id,status FROM inbound_messages WHERE id IN (%s,%s) ORDER BY id", (force, later)
    ).fetchall() == [(force, "done"), (later, "pending")]
    assert db_conn.execute(
        "SELECT status FROM agents_meta WHERE id=%s", (agent_id,)
    ).fetchone() == ("terminated",)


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


@pytest.mark.parametrize("release", ["idle", "restart", "force"])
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
    else:
        with ConnectionPool[psycopg.Connection](
            settings.data_plane.db_url, min_size=1, max_size=1, kwargs={**PG_KEEPALIVE_KWARGS}
        ) as pool:
            _ = await asyncio.to_thread(force_terminate_transaction, agent_id, pool, source="user")

    assert db_conn.execute(
        "SELECT status,payload->>'native_stop_result' FROM inbound_messages "
        "WHERE agent_id=%s AND kind='interrupt' ORDER BY id",
        (agent_id,),
    ).fetchall() == [("done", "target_gone" if release == "idle" else "fenced"), ("pending", None)]


def _stop_receipt(cluster: Cluster, agent_id: int, command_id: int) -> StopRequest:
    cluster.conn.commit()
    result = cluster.conn.execute(
        "SELECT metadata->'native_checkpoint'->'first_stop' FROM checkpoints "
        "WHERE thread_id=%s AND metadata->'native_checkpoint'->>'final'='true' AND "
        "metadata->'native_checkpoint'->'first_stop'->>'command_id'=%s "
        "ORDER BY checkpoint_id DESC LIMIT 1",
        (str(agent_id), str(command_id)),
    ).fetchone()
    assert result is not None
    return StopRequest.model_validate(result[0])


def _assert_user_stop(cluster: Cluster, agent_id: int) -> None:
    [user] = cluster.inbound(agent_id, "interrupt")
    assert user.status == "done"
    stop = _stop_receipt(cluster, agent_id, user.id)
    assert (stop.command_id, stop.kind, stop.source, stop.reason) == (
        user.id,
        "interrupt",
        "user",
        InterruptReason.USER,
    )
    row = cluster.conn.execute(
        "SELECT payload->>'native_stop_result', payload->'native_stop_target', "
        "payload->'native_stop_request' FROM inbound_messages WHERE id=%s",
        (user.id,),
    ).fetchone()
    assert row is not None
    assert row[0] == "stopped"
    assert StopRequest.model_validate(row[2]) == stop
    assert NativeInterruptTarget.model_validate(row[1]) == NativeInterruptTarget(
        generation=stop.generation, lease_id=stop.lease_id, admission_at=stop.admission_at
    )


def _continuation(cluster: Cluster, agent_id: int) -> Inbound:
    [note] = [
        note
        for note in cluster.inbound(agent_id, "system_note")
        if note.source == "self" and "while your turn was unfinished" in note.content
    ]
    return note


@pytest.mark.usefixtures("exec_data_plane")
async def test_gateway_stops_settle_when_sdk_self_terminates(
    cluster: Cluster, tmp_path: Path, gateway_client: httpx.Client
) -> None:
    queued, release = tmp_path / "terminate-queued", tmp_path / "release-terminate"
    hold = _hold(queued, release).splitlines(keepends=True)
    tool = "import meiva, pathlib, time\ntry:\n    meiva.self.terminate()\nfinally:\n" + "".join(
        f"    {line}" for line in hold
    )
    agent_id, _ = cluster.spawn(chat="Run", steps=[Step(code=tool)])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    try:
        await _wait_for(queued)
        [terminate] = cluster.inbound(agent_id, "terminate")
        assert (terminate.source, terminate.status) == ("self", "pending")
        await _user_interrupt(gateway_client, agent_id)
        await _user_interrupt(gateway_client, agent_id)
        await asyncio.wait_for(turn, 20)

        assert cluster.row(agent_id)[0] == "terminated"
        assert cluster.inbound(agent_id, "terminate")[0].status == "done"
        first, second = cluster.inbound(agent_id, "interrupt")
        stop = _stop_receipt(cluster, agent_id, first.id)
        assert (stop.command_id, stop.source, stop.reason) == (
            first.id,
            "user",
            InterruptReason.USER,
        )
        rows = cluster.conn.execute(
            "SELECT id,status,payload->>'native_stop_result',payload->'native_stop_target' "
            "FROM inbound_messages WHERE agent_id=%s AND kind='interrupt' ORDER BY id",
            (agent_id,),
        ).fetchall()
        assert [(row_id, status, result) for row_id, status, result, _ in rows] == [
            (first.id, "done", "stopped"),
            (second.id, "done", "target_gone"),
        ]
        target = NativeInterruptTarget(
            lease_id=stop.lease_id, generation=stop.generation, admission_at=stop.admission_at
        )
        assert [NativeInterruptTarget.model_validate(value) for _, _, _, value in rows] == [
            target,
            target,
        ]
    finally:
        release.touch()
        _ = await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 20)
        await host.close()


@pytest.mark.usefixtures("exec_data_plane")
async def test_gateway_user_stop_wins_while_sdk_self_restart_is_still_unwinding(
    cluster: Cluster, tmp_path: Path, gateway_client: httpx.Client
) -> None:
    queued, release = tmp_path / "restart-queued", tmp_path / "release-restart"
    hold = _hold(queued, release).splitlines(keepends=True)
    tool = (
        "import meiva, pathlib, time\n"
        "try:\n"
        "    meiva.self.restart('review resumption')\n"
        "finally:\n" + "".join(f"    {line}" for line in hold)
    )
    agent_id, model = cluster.spawn(chat="Run", steps=[Step(code=tool), Step(text="resumed")])
    host = await cluster.host()
    turn = host.start_turn(agent_id)
    try:
        await _wait_for(queued)
        [restart] = cluster.inbound(agent_id, "restart")
        assert restart.source == "self" and restart.status == "pending"
        await _user_interrupt(gateway_client, agent_id)
        await asyncio.wait_for(turn, 20)

        _assert_user_stop(cluster, agent_id)
        assert cluster.inbound(agent_id, "restart")[0].status == "done"
        continuation = _continuation(cluster, agent_id)
        assert continuation.status == "pending"
        assert model.calls == 1

        await asyncio.wait_for(host.start_turn(agent_id), 20)
        consumed = _continuation(cluster, agent_id)
        assert consumed.id == continuation.id and consumed.status == "done"
        assert model.calls == 2
    finally:
        release.touch()
        _ = await asyncio.wait_for(asyncio.gather(turn, return_exceptions=True), 20)
        await host.close()


@pytest.mark.usefixtures("exec_data_plane")
async def test_sdk_self_restart_stays_attributed_when_gateway_interrupts_its_continuation(
    cluster: Cluster, tmp_path: Path, gateway_client: httpx.Client
) -> None:
    entered, release = tmp_path / "continuation-started", tmp_path / "release-continuation"
    agent_id, model = cluster.spawn(
        chat="Run",
        steps=[
            Step(code="import meiva\nmeiva.self.restart('self stops first')"),
            Step(code="import pathlib, time\n" + _hold(entered, release)),
        ],
    )
    host = await cluster.host()
    try:
        await asyncio.wait_for(host.start_turn(agent_id), 20)
        [restart] = cluster.inbound(agent_id, "restart")
        assert restart.status == "done" and restart.source == "self"
        first = _stop_receipt(cluster, agent_id, restart.id)
        assert (first.command_id, first.kind, first.source, first.reason) == (
            restart.id,
            "self_restart",
            "self",
            InterruptReason.RESTART,
        )
        continuation = _continuation(cluster, agent_id)
        assert continuation.status == "pending"

        await _interrupt_resumed_turn(cluster, host, gateway_client, agent_id, entered, release)
        consumed = _continuation(cluster, agent_id)
        assert consumed.id == continuation.id and consumed.status == "done"
        assert model.calls == 2
        assert _stop_receipt(cluster, agent_id, restart.id) == first
    finally:
        await host.close()


async def _interrupt_resumed_turn(
    cluster: Cluster,
    host: Host,
    client: httpx.Client,
    agent_id: int,
    entered: Path,
    release: Path,
) -> None:
    resumed = host.start_turn(agent_id)
    try:
        await _wait_for(entered)
        await _user_interrupt(client, agent_id)
        await asyncio.wait_for(resumed, 20)
        _assert_user_stop(cluster, agent_id)
    finally:
        release.touch()
        _ = await asyncio.wait_for(asyncio.gather(resumed, return_exceptions=True), 20)
