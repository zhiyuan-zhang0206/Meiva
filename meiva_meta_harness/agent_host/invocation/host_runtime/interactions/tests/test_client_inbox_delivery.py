from __future__ import annotations

from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.client_inbox import (
    ClientInbox,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import (
    record_hosted,
    set_runner,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _accept(writes: HostLocalWrites, key: str, delivery: InboxDelivery) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user"),
            OperationKey(key),
            InboxKind.USER,
            f"Ledger {key}",
            delivery=delivery,
        )
    ).receipt.inbox_id


def _cloud_writes(root: Path) -> HostLocalWrites:
    agents_dir = root / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True)
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            root / "host.db",
            CLUSTER,
            frozenset({"mini"}),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    set_runner(writes.node.host_db, AGENT, Runner.CLOUD)
    return writes


def test_cloud_inbox_renders_delivery_immediately(tmp_path: Path) -> None:
    writes = _cloud_writes(tmp_path.resolve())
    queued = _accept(writes, "queued", InboxDelivery.QUEUE)
    steered = _accept(writes, "steered", InboxDelivery.STEER)
    inbox = ClientInbox(writes, lambda _agent: (None, None), Runner.CLOUD)
    messages = inbox.pull(AGENT, unread_only=True, after_id=0, limit=50)
    assert [(message["id"], message["delivery"]) for message in messages] == [
        (queued, "queue"),
        (steered, "steer"),
    ]
    assert inbox.message(AGENT, queued)["delivery"] == "queue"
    event = inbox.event(
        AGENT,
        queued,
        agent_alias=305,
        created_at_fallback="2026-12-19T00:00:00Z",
    )
    assert (event.inbox_id, event.agent_uuid, event.agent_alias) == (queued, str(AGENT), 305)
    assert event.from_principal == "user"
    assert event.delivery is InboxDelivery.QUEUE
    assert event.created_at
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("UPDATE host_inbox SET received_at = NULL WHERE id = ?", (queued,))
    fallback = inbox.event(
        AGENT,
        queued,
        agent_alias=305,
        created_at_fallback="2026-12-19T00:00:00Z",
    )
    assert fallback.created_at == "2026-12-19T00:00:00Z"
