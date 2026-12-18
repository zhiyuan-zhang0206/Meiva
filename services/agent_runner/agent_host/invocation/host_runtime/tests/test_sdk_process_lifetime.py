import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.incarnation.host_sdk import ReadSelfTimeline
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.agent_contract import Harness
from base.api_contracts.status import SubscriptionAccount
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    public_key,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.lm.system_note import unwrap_system_note
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.operator_contracts import (
    PendingHarnessRestart,
    QuotaFallbackEntry,
    QuotaTransition,
    StoredRuntimePin,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
    compose_handoff,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.steps import HostSteps
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import (
    HostSDKServer,
)
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk_socket import (
    host_sdk_socket_path,
    serve_host_sdk,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.quota import (
    AccountQuotas,
    QuotaFallback,
)
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
    HostTurnStatus,
)
from services.agent_runner.agent_host.invocation.provider.host_turn import HostHarnessConfig
from services.agent_runner.agent_host.invocation.provider.sdk_tools import ProcessSDKRegistration

_NOW = datetime(2026, 12, 17, tzinfo=UTC)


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
    node = HostLocalNode(home, home / "node.db", log, "mini", False, 0, Lock())
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    record_local(writes.node.node_database, writes.node.local_node, AGENT)
    _ = writes.accept(
        InboundRequest(
            AGENT,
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
    env = {"PATH": os.defpath, "MEIVA_HOME": str(path.parent)}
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
    writes = _host(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        steps = HostSteps(writes, lambda: _NOW)
        delivery = AgentMessageDelivery(writes)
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
    writes = _host(home)
    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        steps = HostSteps(writes, lambda: _NOW)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None, steps=steps)
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        cli = await lifetime.enter_async_context(_caller(path, nested=True))
        registration = await _settled_turn(writes, sdk, cli.pid, _config(home))
        assert await _request(cli, b"identity") == str(AGENT)

        record_host(writes.node.node_database, AGENT, "air", local_node=writes.node.local_node)
        assert (await _request(cli, b"identity")).endswith("unavailable")
        assert (await _request(cli, b"set_steps")).endswith("unavailable")
        registration.close()


@pytest.mark.parametrize("origin", list(Harness))
async def test_self_restart_and_timeline_use_the_authenticated_process(
    tmp_path: Path, origin: Harness
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    target = {
        Harness.MEIVA: Harness.CLAUDE_CODE,
        Harness.CLAUDE_CODE: Harness.CODEX,
        Harness.CODEX: Harness.ANTIGRAVITY,
        Harness.ANTIGRAVITY: Harness.MEIVA,
    }[origin]
    queued: dict[UUID, PendingHarnessRestart] = {}
    pins: dict[UUID, StoredRuntimePin] = {}

    async def available(agent: UUID, entry: QuotaFallbackEntry) -> bool:
        return agent == AGENT and entry.harness == target

    async def switch(agent: UUID, entry: QuotaFallbackEntry, transition: QuotaTransition) -> bool:
        assert entry.harness == target and queued[agent].transition == transition
        pins[agent] = StoredRuntimePin(
            harness=target, model=entry.model, quota_transition=transition
        )
        del queued[agent]
        return True

    accounts = AccountQuotas(
        (
            SubscriptionAccount(provider="claude", account="fixture"),
            SubscriptionAccount(provider="codex", account="fixture"),
            SubscriptionAccount(provider="antigravity", account="fixture"),
        ),
        "fixture",
        home,
        lambda: _NOW,
        tuple,
    )
    fallback = QuotaFallback(
        accounts,
        writes,
        pins.get,
        available,
        switch,
        _Wake().wake,
        timeline=_Wake().wake,
        pending=queued.get,
        queue_restart=queued.__setitem__,
        current=lambda _: origin,
        self_restart=True,
    )

    async def timeline(agent: UUID, request: ReadSelfTimeline) -> LiveTimelinePage:
        assert agent == AGENT and request.before_id is None
        return LiveTimelinePage(entries=(), next_before_id=None)

    async with AsyncExitStack() as lifetime:
        path = host_sdk_socket_path(home, lifetime)
        sdk = HostSDKServer(path, Path(sys.executable), os.getpid(), writes, None)
        sdk.restart = fallback.request_restart
        sdk.timeline.reader = timeline
        _ = await lifetime.enter_async_context(serve_host_sdk(sdk, euid=os.geteuid()))
        caller = await lifetime.enter_async_context(_caller(path, nested=True))
        turns: list[HostTurnInput] = []
        profile = (
            _config(home) if origin is Harness.MEIVA else replace(_config(home), harness=origin)
        )
        registration = await _settled_turn(writes, sdk, caller.pid, profile, turns=turns)
        _ = lifetime.callback(registration.close)
        if origin is Harness.MEIVA:
            registration.close()
            _ = lifetime.enter_context(sdk.register_native_child(turns[0], home, caller.pid))

        assert await _request(caller, f"restart:{target.value}".encode()) == "queued"
        assert await _request(caller, b"timeline") == "0"
        assert pins == {}
        assert await fallback.admit(AGENT, origin)
        assert queued == {}

    async def verify_successor(turn: HostTurnInput) -> HostTurnResult:
        notes = await compose_handoff(executor, turn, inputs=TimestampPolicy.off())
        letter, handoff = (unwrap_system_note(note.text) for note in notes)
        assert letter.partition("\n\n")[2] == " \nGoal: transfer this turn. \u72b6\u6001\r\n" * 800
        assert f"Previous harness: {origin.value}. Current harness: {target.value}." in handoff
        assert "the Agent requested a switch at turn end" in handoff
        return HostTurnResult(
            harness="claude_code",
            session_id="fixture-successor",
            provider_turn_id="fixture-turn",
            evidence_ref="sealed:successor",
        )

    async def read_reply(_agent: UUID, _result: HostTurnResult) -> str:
        return "settled"

    executor = HostTurnExecutor(writes, verify_successor, lambda: _NOW, resolve_reply=read_reply)
    assert await executor.run_next(AGENT) is not None
    assert await executor.run_next(AGENT) is None
