import asyncio
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.legacy_aliases import legacy_alias_payload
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
from base.cluster.authority.peer_contract.trust import PeerContractError
from base.db.sqlite.write import read_transaction
from services.agent_runner.agent_host.invocation.agent_message_delivery import AgentMessageDelivery
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_runtime.config import (
    LegacyAliasConfig,
    NodeConfig,
    SignedDocument,
)
from services.agent_runner.agent_host.invocation.owner_runtime.owner_sdk import (
    OwnerSDKServer,
    owner_sdk_socket_path,
    serve_owner_sdk,
)
from services.agent_runner.agent_host.invocation.owner_runtime.provision import provision
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.owner_turn import OwnerHarnessConfig


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _owner(home: Path) -> OwnerLocalWrites:
    (home / str(AGENT)).mkdir()
    (home / "run").mkdir()
    genesis = signed_membership()
    log = MembershipLog(
        CLUSTER, public_key(KEYS["operator"]), verify_document(genesis).revision.digest
    )
    node = OwnerLocalNode(home, home / "node.db", log, "mini", False, 0, Lock())
    writes = OwnerLocalWrites(node, lambda _origin, agent: agent == AGENT, _Wake())
    writes.append_membership(genesis)
    writes.activate(AGENT, (signed_origin(),))
    _ = writes.accept(
        InboundRequest(
            AGENT,
            0,
            OriginPrincipal("operator:fixture"),
            OperationKey("request"),
            "chat",
            "request",
        )
    )
    return writes


def test_cold_provision_preserves_committed_legacy_aliases(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _owner(home)
    genesis = signed_membership()
    config = NodeConfig(
        node="mini",
        cluster=CLUSTER,
        operator_key=public_key(KEYS["operator"]).hex(),
        genesis_digest=verify_document(genesis).revision.digest,
        membership=[
            SignedDocument(
                payload=genesis.signing_bytes().decode(), signature=genesis.signature.hex()
            )
        ],
        agents=[],
        port=1,
        local_token_file=home / "not-used",
    )
    cut = "a" * 64
    for agent in (AGENT, OTHER_AGENT):
        payload = legacy_alias_payload(CLUSTER, cut, [(42, agent)])
        config.legacy_aliases = LegacyAliasConfig(
            source_sha256=cut,
            document=SignedDocument(
                payload=payload.decode(), signature=KEYS["operator"].sign(payload).hex()
            ),
        )
        if agent == AGENT:
            for _ in range(2):
                index = provision(writes, config, home=home).aliases
                assert index is not None and index.by_alias == {42: AGENT}
        else:
            with pytest.raises(PeerContractError, match="differ from the committed cut"):
                _ = provision(writes, config, home=home)
    config.legacy_aliases = None
    with pytest.raises(PeerContractError, match="cut is missing"):
        _ = provision(writes, config, home=home)


@asynccontextmanager
async def _tool_process(path: Path) -> AsyncGenerator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        str(Path(__file__).with_name("sdk_tool_child.py")),
        str(path),
        str(OTHER_AGENT),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        env={"PATH": os.defpath},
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


async def test_live_sdk_lease_refuses_writes_after_signed_handoff_and_revokes(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _owner(home)
    entered: asyncio.Queue[OwnerTurnInput] = asyncio.Queue()

    async def execute(request: OwnerTurnInput) -> OwnerTurnResult:
        entered.put_nowait(request)
        _ = await asyncio.Event().wait()
        raise AssertionError("test provider unexpectedly completed")

    turns = OwnerTurnExecutor(writes, execute, lambda: datetime(2026, 12, 13, tzinfo=UTC))
    processing = asyncio.create_task(turns.run_next(AGENT))
    try:
        claim = await asyncio.wait_for(entered.get(), 5)
        configs = OwnerHarnessConfig(
            Harness.CLAUDE_CODE, home, {"HOME": str(home)}, Path(sys.executable), home
        )
        delivery = AgentMessageDelivery(writes, KEYS["mini"].sign)
        async with AsyncExitStack() as lifetime:
            path = owner_sdk_socket_path(home, lifetime)
            sdk = OwnerSDKServer(path, Path(sys.executable), os.getpid(), writes, delivery)
            _ = await lifetime.enter_async_context(serve_owner_sdk(sdk, euid=os.geteuid()))
            caller = await lifetime.enter_async_context(_tool_process(path))
            with sdk.tools(claim, configs).register(caller.pid):
                assert await _request(caller, b"identity") == str(AGENT)
                origin = signed_origin()
                writes.observe(AGENT, (origin, signed_handoff(origin, "air")))
                assert (await _request(caller, b"send")).endswith("unavailable")
            assert (await _request(caller, b"identity")).endswith("unauthorized")
        with read_transaction(home / str(AGENT) / "agent.db", timeout_s=3) as conn:
            assert (
                conn.execute(
                    "SELECT 1 FROM sqlite_schema WHERE name='agent_message_outbox'"
                ).fetchone()
                is None
            )
    finally:
        _ = processing.cancel()
        with pytest.raises(asyncio.CancelledError):
            _ = await processing
