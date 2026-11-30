from __future__ import annotations

import asyncio
import shlex
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from threading import Event
from typing import Never
from uuid import UUID, uuid4

import psycopg
import pytest

from base.agents.incarnation.workspace_generation import lock_workspace_generation_marker
from base.db import Database
from base.events.live.bus import EventBus
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.jsonl import read_jsonl_rows
from base.lm.catalog import ModelCatalog
from base.lm.harness.registry import FileSessionRegistry
from base.packages.composer_commands import CommandCatalog
from base.paths import harness_sessions_dir
from gateway.agents.transfer.authority import Operation, reserve_operation
from gateway.tests.transfer.codex_peer import record_path
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster, seed_transfer_agent
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners
from gateway.tests.transfer.test_transfer_fences import (
    generation_path,
    request_transfer,
    seed_codex_agent,
)
from ops.rpc_schemas.transfer import TransferAgentRequest
from services.agent_runner.agent_host.host import AgentHost
from services.agent_runner.agent_host.tests.host_policy import (
    configured_machine,
    configured_policy,
    handoff_timestamps,
)
from services.agent_runner.agent_host.tests.runtime.host_support import HostPools
from services.agent_runner.agent_host.tests.runtime.host_support import host_pools as host_pools


async def _unexpected_native_factory() -> Never:
    raise AssertionError("External transfer wake accessed Native resources")


@asynccontextmanager
async def _hold_marker_lock(home: Path, agent_id: int) -> AsyncGenerator[None]:
    entered, release = Event(), Event()

    def hold() -> None:
        with lock_workspace_generation_marker(home=home, agent_id=agent_id):
            entered.set()
            _ = release.wait(timeout=10)

    task = asyncio.create_task(asyncio.to_thread(hold))
    try:
        assert await asyncio.to_thread(entered.wait, 10)
        yield
    finally:
        release.set()
        await task


def _break_marker(marker: Path, fault: str, previous_marker: bytes, current_marker: bytes) -> None:
    match fault:
        case "missing":
            marker.unlink()
        case "T1":
            _ = marker.write_bytes(previous_marker)
        case "pending":
            _ = marker.write_bytes(current_marker.replace(b"\nready\n", b"\npending\n"))
        case _:
            return


def _set_db_ready(conn: psycopg.Connection, transfer_id: str, *, ready: bool) -> None:
    _ = conn.execute(
        "UPDATE runtime_transfer_results SET ready = %s WHERE transfer_id = %s",
        (ready, transfer_id),
    )
    conn.commit()


def _host(
    home: Path,
    machine: str,
    *,
    pools: HostPools,
    database: Database,
    event_bus: EventBus,
    catalog: ModelCatalog,
    bin_dir: Path,
) -> AgentHost:
    provider_env = {"HOME": str(home.parent), "CODEX_HOME": str(home.parent / ".codex")}
    return AgentHost(
        pool=pools.workload,
        control_pool=pools.control,
        native_factory=_unexpected_native_factory,
        machine=configured_machine(name=machine),
        bus=event_bus,
        db=database,
        catalog=catalog,
        policy=configured_policy(
            environ=provider_env, harness_environ={**provider_env, "PATH": str(bin_dir)}
        ),
        commands=CommandCatalog.system(skills=list, home=home),
        handoff_stamping=handoff_timestamps(),
        home=home,
        runtime_owner=uuid4(),
    )


@pytest.mark.asyncio
async def test_source_admission_refuses_pending_work_during_transfer_reservation(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    host_pools: HostPools,
    database: Database,
    event_bus: EventBus,
    model_catalog: ModelCatalog,
    tmp_path: Path,
) -> None:
    cluster = two_runners
    agent_id = seed_transfer_agent(db_conn, with_settled_incarnation=False)
    _ = db_conn.execute(
        "INSERT INTO inbound_messages (agent_id, kind, content, source) "
        "VALUES (%s, 'chat', 'work already waiting on the source', 'user')",
        (agent_id,),
    )
    db_conn.commit()
    body = TransferAgentRequest(to_machine="runner-b", operation_key="source-reserved")
    ticket = await asyncio.to_thread(
        reserve_operation,
        cluster.client.app.state.db_pool,
        Operation.of("cluster:administrator", agent_id, body),
        agent_id=agent_id,
        transfer_id=uuid4().hex,
        from_machine="runner-a",
        to_machine="runner-b",
        source_harness="meiva",
    )
    assert ticket.state == "PREPARED"
    host = _host(
        cluster.home_a,
        "runner-a",
        pools=host_pools,
        database=database,
        event_bus=event_bus,
        catalog=model_catalog,
        bin_dir=tmp_path,
    )
    try:
        await host.run_turn(agent_id)
        assert host.stats.turns_started == 0
        assert db_conn.execute(
            "SELECT status, runtime_owner, last_admission_at FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone() == ("idling", None, None)
        assert db_conn.execute(
            "SELECT status FROM inbound_messages WHERE agent_id=%s",
            (agent_id,),
        ).fetchall() == [("pending",)]
    finally:
        await host.aclose()


@pytest.mark.parametrize("fault", ["missing", "T1", "pending", "lock_held", "db_not_ready"])
@pytest.mark.asyncio
async def test_hosts_require_current_ready_generation_to_consume_transfer_wake(
    two_runners: TwoRunnerCluster,
    db_conn: psycopg.Connection,
    host_pools: HostPools,
    database: Database,
    event_bus: EventBus,
    model_catalog: ModelCatalog,
    tmp_path: Path,
    fault: str,
) -> None:
    cluster = two_runners
    agent_id = seed_codex_agent(cluster, db_conn)
    _ = request_transfer(cluster, agent_id, target="runner-b", key="T1")
    marker = generation_path(cluster.home_b, agent_id)
    previous_marker = marker.read_bytes()
    _ = request_transfer(cluster, agent_id, target="runner-a", key="T2")
    transfer_id = request_transfer(cluster, agent_id, target="runner-b", key="T3").transfer_id
    current_marker = marker.read_bytes()
    assert transfer_id is not None and previous_marker != current_marker
    _break_marker(marker, fault, previous_marker, current_marker)
    if fault == "db_not_ready":
        _set_db_ready(db_conn, transfer_id, ready=False)

    launches = tmp_path / "launches"
    executable = tmp_path / "codex"
    peer = Path(__file__).with_name("codex_peer.py")
    _ = executable.write_text(
        "#!/bin/sh\n"
        f"echo $$ >> {shlex.quote(str(launches))}\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(peer))}\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    source = _host(
        cluster.home_a,
        "runner-a",
        pools=host_pools,
        database=database,
        event_bus=event_bus,
        catalog=model_catalog,
        bin_dir=tmp_path,
    )
    target = _host(
        cluster.home_b,
        "runner-b",
        pools=host_pools,
        database=database,
        event_bus=event_bus,
        catalog=model_catalog,
        bin_dir=tmp_path,
    )
    try:
        assert await source.pending_inbound_wakes() == []
        await source.run_turn(agent_id)
        assert await target.pending_inbound_wakes() == [agent_id]
        async with (
            _hold_marker_lock(cluster.home_b, agent_id) if fault == "lock_held" else nullcontext()
        ):
            await target.run_turn(agent_id)
        assert not launches.exists()
        assert target.stats.turns_started == 0
        assert db_conn.execute(
            "SELECT workspace_generation, runtime_owner, write_lease_id FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone() == (transfer_id, None, None)

        _ = marker.write_bytes(current_marker)
        if fault == "db_not_ready":
            _set_db_ready(db_conn, transfer_id, ready=True)
        assert await target.pending_inbound_wakes() == [agent_id]
        async with asyncio.timeout(30):
            await target.run_turn(agent_id)
        assert len(launches.read_text(encoding="utf-8").splitlines()) == 1
        _assert_consumed_wake(db_conn, agent_id, transfer_id, target.runtime_owner)
        _assert_record(cluster.home_b, agent_id)
    finally:
        await target.aclose()
        await source.aclose()


def _assert_consumed_wake(
    conn: psycopg.Connection, agent_id: int, transfer_id: str, owner: UUID
) -> None:
    admitted = conn.execute(
        "SELECT workspace_generation, runtime_owner, status, write_lease_id "
        "FROM agents_meta WHERE id=%s",
        (agent_id,),
    ).fetchone()
    assert admitted is not None and admitted[:3] == (transfer_id, owner, "idling")
    assert isinstance(admitted[3], UUID)
    assert conn.execute(
        "SELECT status FROM inbound_messages WHERE agent_id=%s AND kind='chat' "
        "ORDER BY id DESC LIMIT 1",
        (agent_id,),
    ).fetchone() == ("done",)


def _assert_record(home: Path, agent_id: int) -> None:
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    session = registry.load(agent_id, harness="codex")
    assert session is not None
    rollout = record_path(home.parent / ".codex", session.session_id)
    fields: list[object] = []
    for row in read_jsonl_rows(rollout):
        payload = row["payload"]
        assert is_object_dict(payload)
        fields.append(payload.get("type"))
    assert fields.count("task_started") == 1
    assert fields.count("task_complete") == 1
