from __future__ import annotations

import asyncio
import shlex
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from threading import Event
from typing import cast
from uuid import UUID, uuid4

import psycopg
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph.state import CompiledStateGraph

from agent.db import claim_inbound_batch
from agent.state import BaseAgentState
from base.agents.context import MeivaContext
from base.agents.incarnation.workspace_generation import lock_workspace_generation_marker
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from base.lm.harness import HarnessBridge
from base.lm.harness.codex.tests import fake_stdio_server
from gateway.tests.transfer.test_agent_transfer import TwoRunnerCluster
from gateway.tests.transfer.test_agent_transfer import two_runners as two_runners
from gateway.tests.transfer.test_transfer_fences import (
    generation_path,
    request_transfer,
    seed_codex_agent,
)
from services.agent_runner.agent_host.host import AgentHost
from services.agent_runner.agent_host.tests.host_policy import (
    configured_machine,
    configured_policy,
    handoff_timestamps,
)
from services.agent_runner.agent_host.tests.runtime.host_support import HostPools, ScriptedGraph
from services.agent_runner.agent_host.tests.runtime.host_support import host_pools as host_pools


class _ProviderGraph(ScriptedGraph):
    async def ainvoke(
        self, _input: object, /, *, config: object, context: MeivaContext
    ) -> dict[str, object]:
        incarnation = context.original_incarnation
        assert incarnation is not None and context.ops_pool is not None
        batch = await claim_inbound_batch(
            context.ops_pool, incarnation.agent_id, incarnation=incarnation
        )
        assert batch
        bridge = context.harness_bridge
        assert isinstance(bridge, HarnessBridge)
        _ = await bridge.ensure()
        return {"exit_requested": False, "turn_idle": True, "restart_requested": False}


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
    return AgentHost(
        pool=pools.workload,
        control_pool=pools.control,
        checkpointer=cast(AsyncPostgresSaver, object()),
        graph=cast(
            CompiledStateGraph[BaseAgentState, MeivaContext, BaseAgentState, BaseAgentState],
            _ProviderGraph({}),
        ),
        machine=configured_machine(name=machine),
        bus=event_bus,
        db=database,
        catalog=catalog,
        policy=configured_policy(harness_environ={"PATH": str(bin_dir), "HOME": str(home.parent)}),
        handoff_stamping=handoff_timestamps(),
        home=home,
        runtime_owner=uuid4(),
    )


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
    _ = executable.write_text(
        "#!/bin/sh\n"
        f"echo $$ >> {shlex.quote(str(launches))}\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(fake_stdio_server.__file__)}\n",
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
        await target.run_turn(agent_id)
        assert len(launches.read_text(encoding="utf-8").splitlines()) == 1
        admitted = db_conn.execute(
            "SELECT workspace_generation, runtime_owner, write_lease_id FROM agents_meta WHERE id=%s",
            (agent_id,),
        ).fetchone()
        assert admitted is not None and admitted[:2] == (transfer_id, target.runtime_owner)
        assert isinstance(admitted[2], UUID)
    finally:
        await target.aclose()
        await source.aclose()
