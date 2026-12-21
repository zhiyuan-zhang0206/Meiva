from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BridgeBinding, BridgeEvent, BridgeStatus
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
    recorded_schedule_engine,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db import ensure_host_db
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    append_events,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.peer_contract.legacy_aliases import (
    LegacyAliasEntry,
    index_legacy_aliases,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _host(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 0, Lock()
    )
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


@asynccontextmanager
async def _tool_process(path: Path) -> AsyncGenerator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).with_name("sdk_tool_child.py")),
        str(path),
        str(AGENT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={"PATH": os.defpath, "MEIVA_HOME": str(path.parent)},
    )
    try:
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        with suppress(ProcessLookupError):
            process.terminate()
        _ = await asyncio.wait_for(process.wait(), 5)


async def _request(process: asyncio.subprocess.Process, action: bytes) -> str:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(action + b"\n")
    await process.stdin.drain()
    line = await asyncio.wait_for(process.stdout.readline(), 8)
    return line.decode().strip()


async def test_sdk_status_reads_current_bridge_projection(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
    binding = BridgeBinding(
        agent_uuid=AGENT,
        binding_id="a" * 32,
        generation=1,
        provider="antigravity",
        native_session_id="fixture-cascade",
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    now = datetime(2026, 12, 13, tzinfo=UTC)
    db = ensure_host_db(home / "state")
    bridge = HostExternalMcpBridge(
        host_db_path=db,
        schedule_engine=recorded_schedule_engine(db, home, lambda: now),
        default_timezone="UTC",
        local_node="mini",
        darwin=False,
        clock=lambda: now,
        allocate_uuid=lambda: UUID("01900000-0000-7000-8000-000000000017"),
        hub=EventHub(clock=lambda: now),
        writes=writes,
        provider_roster={AGENT: Harness.ANTIGRAVITY},
        aliases=aliases,
        delivery=RecordedTurns(),
        projection=ProjectionReader(writes, now=lambda: now),
        attached_run_status=AttachedRunStatusReader(writes, lambda _agent: binding),
    )
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None, aliases=aliases)
        sdk.register_external_bridge(bridge)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_tool_process(path))
        with sdk.register_harness_process(AGENT, home, caller.pid, disabled=()):
            assert await _request(caller, b"status") == "unavailable"
            _project_running_status(writes, binding)
            assert await _request(caller, b"status") == "running"


def _project_running_status(writes: HostLocalWrites, binding: BridgeBinding) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        append_events(
            conn,
            binding,
            [
                BridgeEvent(
                    binding_id=binding.binding_id,
                    generation=binding.generation,
                    event_id="running",
                    seq=1,
                    payload=BridgeStatus(status="running"),
                )
            ],
        )
