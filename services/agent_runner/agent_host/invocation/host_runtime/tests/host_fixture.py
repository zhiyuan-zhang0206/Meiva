"""One local host, a submitted chat and fixed results, shared by the host turn tests."""

from contextlib import AbstractContextManager
from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)


def register_harness_process(
    sdk: HostSDKServer,
    claim: HostTurnInput,
    home: Path,
    pid: int,
    *,
    disabled: tuple[str, ...] = (),
) -> AbstractContextManager[None]:
    return sdk.register_harness_process(claim.inbound.receipt.agent, home, pid, disabled=disabled)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def fixture_host(directory: Path) -> HostLocalWrites:
    (directory / str(AGENT)).mkdir()
    node = HostLocalNode(
        directory,
        directory / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        0,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def submit_chat(writes: HostLocalWrites, content: str) -> int:
    key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("operator:fixture"),
            OperationKey(f"node-send-v2:{key}"),
            "chat",
            content,
        )
    ).receipt.inbox_id


def fixed_now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def fixed_reply(text: str) -> HostTurnResult:
    return HostTurnResult(
        harness="claude_code",
        session_id="test-session",
        provider_turn_id=text,
        evidence_ref=f"verified-{text}",
        reply_ref=f"reply-{text}",
    )
