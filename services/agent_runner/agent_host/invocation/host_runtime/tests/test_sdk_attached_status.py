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

import httpx

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import (
    LegacyAliasEntry,
    index_legacy_aliases,
)
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_local
from base.lm.harness.antigravity.rpc import AntigravityServer
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    recorded_schedule_engine,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_db import ensure_host_db
from services.agent_runner.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AgyProviderStatus,
    AttachedRunStatusReader,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.external_mcp import EventHub


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _host(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(home, home / "host.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    _ = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("operator:fixture"),
            OperationKey("node-send-v2:0190a000-0000-4a2f-8180-4641140eeb2e"),
            "chat",
            "request",
        )
    )
    return writes


def _pair_directory_identity(writes: HostLocalWrites) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        schema = Path(__file__).resolve().parents[6] / "db" / "schema.sql"
        _ = conn.execute(schema.read_text(encoding="utf-8").split(";", 1)[0])
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            ("a" * 32, b"v" * 32, "fixture-cascade", "/fixture/transcript.jsonl"),
        )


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


async def test_sdk_status_read_stalls_provider_and_returns_unavailable(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    entered: asyncio.Queue[HostTurnInput] = asyncio.Queue()

    async def execute(request: HostTurnInput) -> HostTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("fixture provider unexpectedly completed")

    turns = HostTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    aliases = index_legacy_aliases((LegacyAliasEntry(alias=42, agent=AGENT),))
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        _pair_directory_identity(writes)

        async def stalled(request: httpx.Request) -> httpx.Response:
            del request
            await asyncio.sleep(30)
            return httpx.Response(200, content=b"{}")

        async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as provider_http:
            provider = AgyProviderStatus(
                home_dir=home,
                environ={},
                server=AntigravityServer("127.0.0.1:1", "fixture-ticket"),
                http_client=provider_http,
            )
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
                provider_roster={AGENT: Harness.CLAUDE_CODE},
                aliases=aliases,
                turns=turns,
                attached_run_status=AttachedRunStatusReader(writes, provider),
            )
            async with AsyncExitStack() as lifetime:
                path = host_sdk_socket_path(home, lifetime)
                sdk = HostSDKServer(
                    path,
                    Path(sys.executable),
                    os.getpid(),
                    writes,
                    None,
                    aliases=aliases,
                )
                sdk.register_external_bridge(bridge)
                _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
                caller = await lifetime.enter_async_context(_tool_process(path))
                configs = HostHarnessConfig(
                    Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
                )
                launch = sdk.tools(claim, configs)
                with launch.register(caller.pid):
                    started = asyncio.get_running_loop().time()
                    assert await _request(caller, b"status") == "unavailable"
                    elapsed = asyncio.get_running_loop().time() - started
                assert elapsed < 5.5
    finally:
        _ = processing.cancel()
        with suppress(asyncio.CancelledError):
            _ = await processing
