from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.api_contracts.inbox_delivery import InboxDelivery
from base.api_contracts.live_chat import AttachedRunStatus
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.paths import repo_root
from services.agent_runner.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_inbox import (
    AttachedInbox,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.record_free import (
    RecordFreeInbox,
)
from services.agent_runner.external_mcp import EventHub
from services.agent_runner.external_mcp.client_inbox import ClientScope

_BINDING = "a" * 32
_PAIRING = "attached-delivery-pairing"
_CASCADE = "fixture-cascade"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(root: Path) -> HostLocalWrites:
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
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    record = root / "transcript_full.jsonl"
    _ = record.write_bytes(b"")
    schema = (repo_root() / "db" / "schema.sql").read_text(encoding="utf-8")
    per_agent = schema.split("-- Host-level webhook subscriptions")[0]
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for statement in per_agent.split(";"):
            if statement.strip():
                _ = conn.execute(statement)
        _ = conn.execute(
            "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
            (
                _BINDING,
                hashlib.sha256(_PAIRING.encode()).digest(),
                _CASCADE,
                str(record),
            ),
        )
    return writes


def _accept(writes: HostLocalWrites, key: str, delivery: InboxDelivery) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user"),
            OperationKey(key),
            "chat",
            f"Ledger {key}",
            delivery=delivery,
        )
    ).receipt.inbox_id


def _record_free_writes(root: Path) -> HostLocalWrites:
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
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    schema = (repo_root() / "db" / "schema.sql").read_text(encoding="utf-8")
    per_agent = schema.split("-- Host-level webhook subscriptions")[0]
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for statement in per_agent.split(";"):
            if statement.strip():
                _ = conn.execute(statement)
        _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")
    return writes


async def test_attached_inbox_releases_held_queue_with_a_steer_in_arrival_order(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve())
    now = datetime(2026, 12, 19, tzinfo=UTC)
    status: dict[str, AttachedRunStatus] = {"value": "running"}

    async def provider(_cascade: str) -> AttachedRunStatus:
        return status["value"]

    hub = EventHub(clock=lambda: now, mint_secret=lambda: "fixture-secret")
    inbox = AttachedInbox(writes, {AGENT}, hub, AttachedRunStatusReader(writes, provider))
    loop = asyncio.get_running_loop()
    stream, hints = hub.subscribe_stream(f"{AGENT}:{_BINDING}", coalesce=True)
    stop = asyncio.Event()
    watcher = asyncio.create_task(inbox.watch_records(stop))
    try:
        queued = _accept(writes, "queued while running", InboxDelivery.QUEUE)
        inbox.hint(AGENT, loop)
        for _ in range(100):
            if AGENT in inbox.held:
                break
            await asyncio.sleep(0.01)
        assert AGENT in inbox.held
        assert hints.empty()
        scope = ClientScope(str(AGENT), _BINDING, _PAIRING)
        assert await inbox.pull(scope, _CASCADE, after_id=0, limit=50) == []

        steered = _accept(writes, "steer while running", InboxDelivery.STEER)
        inbox.hint(AGENT, loop)
        hint = await asyncio.wait_for(hints.get(), 2)
        assert hint.event_type == "inbox_hint"
        pulled = await inbox.pull(scope, _CASCADE, after_id=0, limit=50)
        assert [(item["id"], item["delivery"]) for item in pulled] == [
            (queued, "queue"),
            (steered, "steer"),
        ]
        assert AGENT not in inbox.held
        acked = await inbox.ack(scope, _CASCADE, queued)
        assert acked["acked"] == 1
        acked = await inbox.ack(scope, _CASCADE, steered)
        assert acked["acked"] == 1
    finally:
        stop.set()
        inbox.changed.set()
        await watcher
        hub.unsubscribe_stream(stream, hints)


async def test_attached_inbox_holds_queue_after_a_steer_until_its_run_is_idle(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve())
    now = datetime(2026, 12, 19, tzinfo=UTC)
    status: dict[str, AttachedRunStatus] = {"value": "running"}

    async def provider(_cascade: str) -> AttachedRunStatus:
        return status["value"]

    hub = EventHub(clock=lambda: now, mint_secret=lambda: "fixture-secret")
    inbox = AttachedInbox(writes, {AGENT}, hub, AttachedRunStatusReader(writes, provider))
    loop = asyncio.get_running_loop()
    stream, hints = hub.subscribe_stream(f"{AGENT}:{_BINDING}", coalesce=True)
    stop = asyncio.Event()
    watcher = asyncio.create_task(inbox.watch_records(stop))
    try:
        steered = _accept(writes, "steer while running", InboxDelivery.STEER)
        inbox.hint(AGENT, loop)
        hint = await asyncio.wait_for(hints.get(), 2)
        assert hint.event_type == "inbox_hint"
        scope = ClientScope(str(AGENT), _BINDING, _PAIRING)
        pulled = await inbox.pull(scope, _CASCADE, after_id=0, limit=50)
        assert [(item["id"], item["delivery"]) for item in pulled] == [(steered, "steer")]
        acked = await inbox.ack(scope, _CASCADE, steered)
        assert acked["acked"] == 1

        queued = _accept(writes, "queue after steer", InboxDelivery.QUEUE)
        inbox.hint(AGENT, loop)
        for _ in range(100):
            if AGENT in inbox.held:
                break
            await asyncio.sleep(0.01)
        assert AGENT in inbox.held
        assert hints.empty()
        assert await inbox.pull(scope, _CASCADE, after_id=0, limit=50) == []

        status["value"] = "idle"
        inbox.changed.set()
        released = await asyncio.wait_for(hints.get(), 2)
        assert released.event_type == "inbox_hint"
        pulled = await inbox.pull(scope, _CASCADE, after_id=0, limit=50)
        assert [(item["id"], item["delivery"]) for item in pulled] == [(queued, "queue")]
        assert AGENT not in inbox.held
    finally:
        stop.set()
        inbox.changed.set()
        await watcher
        hub.unsubscribe_stream(stream, hints)


async def test_attached_inbox_pull_skips_status_read_when_nothing_is_withheld(
    tmp_path: Path,
) -> None:
    writes = _writes(tmp_path.resolve())
    now = datetime(2026, 12, 19, tzinfo=UTC)
    reads = 0

    async def provider(_cascade: str) -> AttachedRunStatus:
        nonlocal reads
        reads += 1
        return "running"

    hub = EventHub(clock=lambda: now, mint_secret=lambda: "fixture-secret")
    inbox = AttachedInbox(writes, {AGENT}, hub, AttachedRunStatusReader(writes, provider))
    scope = ClientScope(str(AGENT), _BINDING, _PAIRING)
    steered = _accept(writes, "steer while running", InboxDelivery.STEER)
    pulled = await inbox.pull(scope, _CASCADE, after_id=0, limit=50)
    assert [(item["id"], item["delivery"]) for item in pulled] == [(steered, "steer")]
    assert reads == 0


def test_record_free_inbox_renders_delivery_immediately(tmp_path: Path) -> None:
    writes = _record_free_writes(tmp_path.resolve())
    queued = _accept(writes, "queued", InboxDelivery.QUEUE)
    steered = _accept(writes, "steered", InboxDelivery.STEER)
    inbox = RecordFreeInbox(writes, lambda _agent: (None, None))
    messages = inbox.pull(AGENT, unread_only=True, after_id=0, limit=50)
    assert [(message["id"], message["delivery"]) for message in messages] == [
        (queued, "queue"),
        (steered, "steer"),
    ]
    assert inbox.message(AGENT, queued)["delivery"] == "queue"
    event = inbox.event(
        AGENT,
        queued,
        agent_alias=405,
        created_at_fallback="2026-12-19T00:00:00Z",
    )
    assert (event.inbox_id, event.agent_uuid, event.agent_alias) == (queued, str(AGENT), 405)
    assert event.from_principal == "user"
    assert event.delivery is InboxDelivery.QUEUE
    assert event.created_at
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("DELETE FROM host_inbox_received WHERE inbox_id = ?", (queued,))
    fallback = inbox.event(
        AGENT,
        queued,
        agent_alias=405,
        created_at_fallback="2026-12-19T00:00:00Z",
    )
    assert fallback.created_at == "2026-12-19T00:00:00Z"
