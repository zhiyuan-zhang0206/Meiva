import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_handoff,
    signed_membership,
    signed_origin,
    verify_document,
)
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.host_sdk import (
    HostSDKServer,
)
from services.agent_runner.agent_host.invocation.host_runtime.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.agy_mcp_workspace import (
    PinnedWorkspaceRead,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import ProcessSDKRegistration

_NOW = datetime(2026, 12, 17, tzinfo=UTC)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _owner(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    _ = writes.accept(
        InboundRequest(
            AGENT,
            0,
            OriginPrincipal("operator:fixture"),
            OperationKey("node-send-v2:00000000-0000-4000-9000-00000000f01a"),
            "chat",
            "request",
        )
    )
    return writes


@asynccontextmanager
async def _caller(path: Path, *, nested: bool) -> AsyncGenerator[asyncio.subprocess.Process]:
    """An SDK caller; nested, it runs as the child of the returned process."""
    env = {"PATH": os.defpath, "MEIVA_HOME": str(path.parent), "MEIVA_CONFIG_FETCH": "skip"}
    child = str(Path(__file__).with_name("sdk_tool_child.py"))
    pipe = asyncio.subprocess.PIPE
    if nested:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            child,
            "--as-child",
            str(path),
            str(OTHER_AGENT),
            stdin=pipe,
            stdout=pipe,
            env=env,
        )
    else:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            child,
            str(path),
            str(OTHER_AGENT),
            stdin=pipe,
            stdout=pipe,
            env=env,
        )
    try:
        yield process
    finally:
        if process.stdin is not None:
            process.stdin.close()
        with suppress(ProcessLookupError):
            _ = await asyncio.wait_for(process.wait(), 5)


async def _request(process: asyncio.subprocess.Process, action: bytes) -> str:
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write(action + b"\n")
    await process.stdin.drain()
    return (await asyncio.wait_for(process.stdout.readline(), 8)).decode().strip()


def _config(home: Path) -> HostHarnessConfig:
    return HostHarnessConfig(
        Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
    )


async def _settled_turn(
    writes: HostLocalWrites,
    sdk: HostSDKServer,
    pid: int,
    config: HostHarnessConfig,
    turns: list[HostTurnInput] | None = None,
) -> ProcessSDKRegistration:
    """Run one host turn whose provider registers `pid` and leaves it open when the turn settles."""
    registration = ProcessSDKRegistration()

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        if turns is not None:
            turns.append(turn)
        registration.follow(sdk.tools(turn, config), pid)
        return HostTurnResult(
            harness="claude_code",
            session_id="fixture-session",
            provider_turn_id="fixture-turn",
            evidence_ref="sealed:fixture",
            reply_ref="reply:fixture",
        )

    async def resolve(_agent: UUID, _result: HostTurnResult) -> str:
        return "settled"

    executor = HostTurnExecutor(writes, execute, lambda: _NOW, resolve_reply=resolve)
    record = await executor.run_next(AGENT)
    assert record is not None and record.status is HostTurnStatus.COMPLETED
    return registration


async def test_sdk_follows_the_provider_process_after_its_turn_settled(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _owner(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        steps = HostSteps(writes, lambda: _NOW)
        delivery = AgentMessageDelivery(writes, KEYS["mini"].sign)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery, steps=steps)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        outsider = await lifetime.enter_async_context(_caller(path, nested=False))
        registration = await _settled_turn(writes, sdk, cli.pid, _config(home))

        # A turn the CLI started by itself, or its background sub-agent, calls after the host turn.
        assert await _request(cli, b"identity") == str(AGENT)
        assert await _request(cli, b"set_steps") == "1"
        assert await _request(cli, b"send") == "accepted"
        assert (await _request(outsider, b"identity")).endswith("unauthorized")

        registration.close()
        assert (await _request(cli, b"identity")).endswith("unauthorized")


async def test_sdk_refuses_the_process_once_its_agent_moved(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _owner(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        steps = HostSteps(writes, lambda: _NOW)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None, steps=steps)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        registration = await _settled_turn(writes, sdk, cli.pid, _config(home))
        assert await _request(cli, b"identity") == str(AGENT)

        origin = signed_origin()
        away = signed_handoff(origin, "air")
        writes.observe(AGENT, (origin, away))
        assert (await _request(cli, b"identity")).endswith("unavailable")
        assert (await _request(cli, b"set_steps")).endswith("unavailable")

        writes.activate(AGENT, (origin, away, signed_handoff(away, "mini")))
        with writes.local_turn_transaction(AGENT, write=False) as (_conn, state):
            assert state.writable and state.placement.generation == 2
        assert (await _request(cli, b"identity")).endswith("unavailable")
        registration.close()


async def test_each_input_to_a_registered_process_gets_its_own_workspace_reads(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _owner(home)
    content = b"pinned primary text"
    _ = (home / "primary.txt").write_bytes(content)
    config = replace(
        _config(home),
        harness=Harness.ANTIGRAVITY,
        antigravity_workspace_reads={
            "primary": PinnedWorkspaceRead(Path("primary.txt"), sha256(content).digest())
        },
    )
    read = f"workspace primary {AGENT}".encode()
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=False))
        opened: list[HostTurnInput] = []
        registration = await _settled_turn(writes, sdk, cli.pid, config, opened)
        (scope,) = sdk.tools(opened[0], config).workspace_mcp
        assert scope.authorize(cli.pid, str(AGENT))
        assert await _request(cli, read) == content.decode()
        assert (await _request(cli, read)).endswith("unauthorized"), "one read per input"

        registration.follow(sdk.tools(opened[0], config), cli.pid)
        assert scope.authorize(cli.pid, str(AGENT))
        assert await _request(cli, read) == content.decode()
        registration.close()
        assert not scope.authorize(cli.pid, str(AGENT))
