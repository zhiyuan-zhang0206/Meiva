"""Peer reads on `HostCapabilityService`: status, last message and machine snapshots."""

from __future__ import annotations

from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.harness.values import AttachedRunStatus
from base.api_contracts.host.agent_roster import RosterAgent
from base.api_contracts.host.peer_capability import (
    AgentMessageRow,
    AgentStatusRow,
    InterruptAgentResult,
    SendMessageResult,
    SpawnAgentQuery,
    SpawnAgentResult,
)
from meiva.support.host_sdk import InterruptAgent, SpawnAgent
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import (
    read_peer_message as read_peer_message_snapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.peer import (
    read_peer_status as read_peer_status_snapshot,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.service import (
    AgentCaller,
    ExternalCaller,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
)
from meiva_meta_harness.domain.inbox.host_write import (
    EXTERNAL_MCP_PRINCIPAL,
    NotCurrentHostError,
    OperationKey,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication

from .service_fixture import (
    CHILD,
    GRANDCHILD,
    NOW,
    REMOTE,
    ROOT,
    RecordedBirths,
    RecordedCalls,
    RecordedDelivery,
    RecordedDirectory,
    RecordedHostDeliver,
    RecordedPeer,
    RecordedPeerStatus,
    capability_host,
)


async def test_local_status_prefers_attached_and_falls_back_to_running(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    assert (await host.service.read_peer_status(405, ExternalCaller(None))).status == "idling"
    host.peer.turns.active_turns[ROOT] = "autonomous-turn"
    assert (await host.service.read_peer_status(405, ExternalCaller(None))).status == "running"
    host.peer.attached[ROOT] = "idle"
    row = await host.service.read_peer_status(str(ROOT), ExternalCaller(None))
    assert row == AgentStatusRow(
        uuid=str(ROOT),
        alias=405,
        label=None,
        status="idling",
        working=False,
        active=False,
        liveness="idle",
    )
    host.peer.attached[ROOT] = "unavailable"
    assert (await host.service.read_peer_status(405, ExternalCaller(None))).status == "unavailable"


async def test_remote_status_uses_node_calls_or_reports_unavailable(tmp_path: Path) -> None:
    calls = RecordedCalls(status="running")
    host = capability_host(tmp_path / "remote", peer=RecordedPeer(calls=calls))
    row = await host.service.read_peer_status(407, ExternalCaller(None))
    assert row == AgentStatusRow(
        uuid=str(GRANDCHILD),
        alias=407,
        label=None,
        status="running",
        working=True,
        active=True,
        liveness="working",
    )
    assert calls.requests[0][0] is None
    assert calls.requests[0][1] == GRANDCHILD

    caller = AgentCaller(ROOT, lambda _grant: True, lambda: None, lambda _conn: None, nullcontext)
    _ = await host.service.read_peer_status(407, caller)
    assert calls.requests[1][0] == ROOT

    no_route = capability_host(tmp_path / "no-route")
    assert (
        await no_route.service.read_peer_status(407, ExternalCaller(None))
    ).status == "unavailable"

    failed = capability_host(
        tmp_path / "failed", peer=RecordedPeer(calls=RecordedCalls(status=ValueError("bad")))
    )
    assert (
        await failed.service.read_peer_status(407, ExternalCaller(None))
    ).status == "unavailable"

    denied = capability_host(
        tmp_path / "denied", peer=RecordedPeer(calls=RecordedCalls(status=PermissionError("no")))
    )
    with pytest.raises(PermissionError):
        _ = await denied.service.read_peer_status(407, ExternalCaller(None))


async def test_unknown_status_fails_fast_and_unknown_or_ambiguous_targets_are_refused(
    tmp_path: Path,
) -> None:
    async def bogus_attached(_agent: object) -> AttachedRunStatus | None:
        return "bogus"  # type: ignore[return-value]

    with pytest.raises(ValueError, match="Unknown attached run status"):
        _ = await read_peer_status_snapshot(
            cluster_uuid=ROOT,
            host_node="mini",
            local_node="mini",
            read_running=lambda _agent: None,
            read_attached=bogus_attached,
            agent_calls=None,
        )

    host = capability_host(tmp_path)
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await host.service.read_peer_status(999, ExternalCaller(None))
    host.agents.ambiguous.add(405)
    with pytest.raises(ValueError, match="ambiguous"):
        _ = await host.service.read_peer_status(405, ExternalCaller(None))


async def test_last_message_reads_local_replies_and_remote_peers(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    host.peer.turns.replies[ROOT] = None
    assert (await host.service.read_peer_message(405, ExternalCaller(None))) == AgentMessageRow(
        uuid=str(ROOT), alias=405, label=None, text=None
    )
    host.peer.turns.replies[CHILD] = "local reply"
    assert (await host.service.read_peer_message(406, ExternalCaller(None))) == AgentMessageRow(
        uuid=str(CHILD), alias=406, label=None, text="local reply"
    )

    calls = RecordedCalls(last_message="remote reply")
    remote = capability_host(tmp_path / "remote", peer=RecordedPeer(calls=calls))
    row = await remote.service.read_peer_message(407, ExternalCaller(None))
    assert row == AgentMessageRow(uuid=str(GRANDCHILD), alias=407, label=None, text="remote reply")
    assert calls.requests[0][0] is None

    missing = capability_host(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="Cannot read remote last message on air"):
        _ = await missing.service.read_peer_message(407, ExternalCaller(None))
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await missing.service.read_peer_message(999, ExternalCaller(None))


async def test_an_inline_publication_wins_over_the_latest_turn_reply(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    host.peer.turns.replies[ROOT] = "turn reply"
    with host.writes.local_turn_transaction(ROOT, write=True) as (conn, _):
        _ = append_inline_publication(
            conn,
            "inline-last",
            "inline reply",
            created_at=NOW,
        )
    row = await host.service.read_peer_message(405, ExternalCaller(None))
    assert row == AgentMessageRow(uuid=str(ROOT), alias=405, label=None, text="inline reply")


async def test_an_inline_publication_read_does_not_resolve_the_peer_host(tmp_path: Path) -> None:
    host = capability_host(tmp_path)
    with host.writes.local_turn_transaction(ROOT, write=True) as (conn, _):
        _ = append_inline_publication(conn, "inline-last", "inline reply", created_at=NOW)

    def unexpected_host() -> str | None:
        raise AssertionError("an inline publication must not resolve the peer host")

    message = await read_peer_message_snapshot(
        cluster_uuid=ROOT,
        host_node=unexpected_host,
        local_node="mini",
        latest_reply=ProjectionReader(host.writes, now=lambda: NOW).read_latest_reply,
        agent_calls=None,
    )
    assert message == "inline reply"


async def test_machines_report_local_and_remote_status_and_harnesses(tmp_path: Path) -> None:
    status = RecordedPeerStatus(endpoints=frozenset({"air"}), states={"air": "responding"})
    host = capability_host(
        tmp_path / "observed",
        peer=RecordedPeer(
            peer_status=status,
            available_harnesses=("meiva", "codex"),
        ),
    )
    rows = await host.service.list_machines()
    assert rows == [
        {
            "name": "air",
            "status": "online",
            "local": False,
            "harnesses": ["antigravity"],
        },
        {
            "name": "mini",
            "status": "online",
            "local": True,
            "harnesses": ["meiva", "codex"],
        },
    ]

    status.states["air"] = "unavailable"
    assert (await host.service.list_machines())[0]["status"] == "offline"
    assert (await host.service.list_machines())[0]["harnesses"] == []
    unconfigured = capability_host(tmp_path / "unconfigured")
    assert (await unconfigured.service.list_machines())[0]["status"] == "offline"


def _agent_caller(
    agent: UUID = ROOT,
    *,
    claim: Callable[[Connection], None] | None = None,
    scope_events: list[str] | None = None,
) -> AgentCaller:
    def authorize(_conn: Connection) -> None:
        if claim is not None:
            claim(_conn)

    def scope() -> AbstractContextManager[None]:
        if scope_events is None:
            return nullcontext()
        events = scope_events

        @contextmanager
        def entered() -> Generator[None]:
            events.append("enter")
            yield None
            events.append("exit")

        return entered()

    return AgentCaller(agent, lambda _grant: True, lambda: None, authorize, scope)


async def test_sdk_send_enqueues_through_the_agent_outbox_with_its_claim(tmp_path: Path) -> None:
    claims: list[object] = []
    host = capability_host(
        tmp_path, peer=RecordedPeer(delivery=RecordedDelivery(), allocate_uuid=lambda: UUID(int=1))
    )
    caller = _agent_caller(CHILD, claim=claims.append)
    result = await host.service.send_message(405, "hello", caller, operation_key="sdk-op")
    assert result is None
    assert host.peer.delivery is not None
    assert host.peer.delivery.enqueued == [
        (CHILD, ROOT, OperationKey("sdk-op"), "hello", "chat", None)
    ]
    assert len(claims) == 1
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await host.service.send_message(999, "hello", caller, operation_key="sdk-op")
    host.agents.ambiguous.add(405)
    with pytest.raises(ValueError, match="ambiguous"):
        _ = await host.service.send_message(405, "hello", caller, operation_key="sdk-op")

    no_delivery = capability_host(tmp_path / "no-delivery")
    with pytest.raises(NotCurrentHostError, match="delivery"):
        _ = await no_delivery.service.send_message(
            405, "hello", _agent_caller(CHILD), operation_key="sdk-op"
        )


async def test_sdk_peer_effects_trust_a_remote_uuid_unknown_to_routing(tmp_path: Path) -> None:
    delivery = RecordedDelivery()
    calls = RecordedCalls(interrupted=True)
    host = capability_host(tmp_path, peer=RecordedPeer(delivery=delivery, calls=calls))
    caller = _agent_caller(CHILD)
    assert (
        await host.service.send_message(REMOTE, "hello", caller, operation_key="remote-send")
        is None
    )
    assert delivery.enqueued == [
        (CHILD, REMOTE, OperationKey("remote-send"), "hello", "chat", None)
    ]
    assert (
        await host.service.interrupt_agent(
            REMOTE, caller, message="stop", operation_key="remote-int"
        )
        is True
    )
    assert calls.requests == [
        (CHILD, REMOTE, InterruptAgent(target=REMOTE, message="stop", operation_key="remote-int"))
    ]
    assert (
        await host.service.send_message("405", "alias", caller, operation_key="alias-send") is None
    )
    assert delivery.enqueued[-1] == (
        CHILD,
        ROOT,
        OperationKey("alias-send"),
        "alias",
        "chat",
        None,
    )
    with pytest.raises(LookupError, match=f"Unknown agent: {REMOTE}"):
        _ = await host.service.send_message(
            str(REMOTE), "hello", ExternalCaller(str(CHILD)), operation_key="ext-send"
        )
    with pytest.raises(LookupError, match=f"Unknown agent: {REMOTE}"):
        _ = await host.service.interrupt_agent(
            str(REMOTE), ExternalCaller(None), message=None, operation_key=None
        )


async def test_external_send_accepts_locally_or_delivers_to_a_peer(tmp_path: Path) -> None:
    host = capability_host(
        tmp_path / "local", peer=RecordedPeer(host_deliver=RecordedHostDeliver())
    )
    caller = str(CHILD)
    result = await host.service.send_message(
        405, "local ping", ExternalCaller(caller), operation_key="mcp-local"
    )
    assert result == SendMessageResult(
        uuid=str(ROOT),
        alias=405,
        label=None,
        delivered=True,
        inbox_id=result.inbox_id,
    )
    assert result.inbox_id is not None
    with host.writes.local_turn_transaction(ROOT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, ROOT, after_id=0, limit=10)
    assert [(fact.content, fact.receipt.principal.value) for fact in facts] == [
        ("local ping", f"agent:{caller}")
    ]
    assert host.peer.host_deliver is not None and host.peer.host_deliver.calls == []

    allocated = UUID("0190a000-0000-7000-8000-000000000900")
    remote = capability_host(
        tmp_path / "remote",
        peer=RecordedPeer(host_deliver=RecordedHostDeliver(), allocate_uuid=lambda: allocated),
    )
    sent = await remote.service.send_message(
        407, "remote ping", ExternalCaller(caller), operation_key=None
    )
    assert sent == SendMessageResult(
        uuid=str(GRANDCHILD),
        alias=407,
        label=None,
        delivered=True,
        inbox_id=77,
    )
    assert remote.peer.host_deliver is not None
    assert remote.peer.host_deliver.calls == [
        {
            "target_node": "air",
            "target_agent": GRANDCHILD,
            "sender_principal": f"agent:{caller}",
            "operation_key": f"ext-mcp:{allocated}",
            "content": "remote ping",
            "kind": "chat",
            "payload_json": None,
            "delivery": None,
        }
    ]
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await remote.service.send_message(
            999, "ping", ExternalCaller(caller), operation_key="op"
        )
    with pytest.raises(PermissionError, match="verified caller"):
        _ = await remote.service.send_message(407, "ping", ExternalCaller(None), operation_key="op")
    missing = capability_host(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="peer delivery unavailable"):
        _ = await missing.service.send_message(
            407, "ping", ExternalCaller(caller), operation_key="op"
        )


@pytest.mark.parametrize("delivery", [None, InboxDelivery.STEER, InboxDelivery.QUEUE])
async def test_sdk_send_carries_the_delivery_choice_to_the_agent_outbox(
    tmp_path: Path, delivery: InboxDelivery | None
) -> None:
    recorded = RecordedDelivery()
    host = capability_host(tmp_path, peer=RecordedPeer(delivery=recorded))
    result = await host.service.send_message(
        405, "hello", _agent_caller(CHILD), operation_key="sdk-delivery", delivery=delivery
    )
    assert result is None
    assert recorded.enqueued == [
        (CHILD, ROOT, OperationKey("sdk-delivery"), "hello", "chat", delivery)
    ]


@pytest.mark.parametrize(
    ("delivery", "stored"),
    [
        (None, InboxDelivery.STEER),
        (InboxDelivery.STEER, InboxDelivery.STEER),
        (InboxDelivery.QUEUE, InboxDelivery.QUEUE),
    ],
)
async def test_external_send_carries_delivery_locally_and_remotely(
    tmp_path: Path, delivery: InboxDelivery | None, stored: InboxDelivery
) -> None:
    host = capability_host(
        tmp_path / "local", peer=RecordedPeer(host_deliver=RecordedHostDeliver())
    )
    caller = str(CHILD)
    result = await host.service.send_message(
        405, "local ping", ExternalCaller(caller), operation_key="mcp-local", delivery=delivery
    )
    assert result.inbox_id is not None
    with host.writes.local_turn_transaction(ROOT, write=False) as (conn, _):
        facts = read_inbound_facts(conn, ROOT, after_id=0, limit=10)
    assert [(fact.content, fact.delivery) for fact in facts] == [("local ping", stored)]
    assert host.peer.host_deliver is not None and host.peer.host_deliver.calls == []

    remote = capability_host(
        tmp_path / "remote", peer=RecordedPeer(host_deliver=RecordedHostDeliver())
    )
    sent = await remote.service.send_message(
        407, "remote ping", ExternalCaller(caller), operation_key="mcp-remote", delivery=delivery
    )
    assert sent.inbox_id == 77
    assert remote.peer.host_deliver is not None
    assert remote.peer.host_deliver.calls[-1]["delivery"] == delivery


async def test_sdk_spawn_uses_the_live_scope_for_local_and_remote_children(
    tmp_path: Path,
) -> None:
    scope_events: list[str] = []
    births = RecordedBirths(machines={None: "mini", "air": "air"})
    calls = RecordedCalls(spawn_alias=601)
    claims: list[object] = []
    host = capability_host(tmp_path / "local", peer=RecordedPeer(births=births, calls=calls))
    caller = _agent_caller(ROOT, claim=claims.append, scope_events=scope_events)
    local = SpawnAgent(model="m", label="local-worker")
    alias = await host.service.spawn_agent(local, caller)
    assert alias == 501
    assert births.children == [(ROOT, local)]
    assert scope_events == ["enter", "exit"]

    remote = SpawnAgent(model="m", label="remote-worker", machine="air")
    alias = await host.service.spawn_agent(remote, caller)
    assert alias == 601
    assert births.remote_authorized == [(ROOT, remote)]
    assert calls.spawned_remote == [(ROOT, 405, "air", remote)]
    assert len(claims) == 1
    assert scope_events == ["enter", "exit", "enter", "exit"]

    no_calls = capability_host(tmp_path / "no-calls", peer=RecordedPeer(births=births))
    with pytest.raises(NotCurrentHostError, match="peer agent calls"):
        _ = await no_calls.service.spawn_agent(remote, _agent_caller(ROOT))
    no_births = capability_host(tmp_path / "no-births")
    with pytest.raises(PermissionError):
        _ = await no_births.service.spawn_agent(local, _agent_caller(ROOT))


async def test_external_spawn_records_the_spawner(tmp_path: Path) -> None:
    births = RecordedBirths(machines={None: "mini", "air": "air"})
    host = capability_host(tmp_path / "local", peer=RecordedPeer(births=births))
    caller = ExternalCaller(str(ROOT))
    query = SpawnAgentQuery(
        caller=str(ROOT),
        model="m",
        harness=Harness.CODEX,
        prompt="task",
        label="kid",
        display_to_user=True,
    )
    result = await host.service.spawn_agent(query, caller)
    assert result == SpawnAgentResult(
        alias=502,
        uuid=str(births.external_child),
        harness=Harness.CODEX,
        model="m",
        machine="mini",
    )
    assert result.harness is Harness.CODEX
    assert len(births.external_children) == 1
    request, spawner = births.external_children[0]
    assert spawner == ROOT
    assert request.model_dump(mode="json") == {
        "action": "spawn",
        "prompt": "task",
        "label": "kid",
        "harness": "codex",
        "model": "m",
        "reasoning_effort": None,
        "machine": None,
        "display_to_user": True,
    }


async def test_external_spawn_remote_result_uuid_and_refusals(tmp_path: Path) -> None:
    births = RecordedBirths(machines={None: "mini", "air": "air"})
    child_uuid = UUID("0190a000-0000-7000-8000-000000000888")
    calls = RecordedCalls(spawn_alias=601)
    births.lookup_aliases[601] = child_uuid
    caller = ExternalCaller(str(ROOT))
    host = capability_host(tmp_path / "remote", peer=RecordedPeer(births=births, calls=calls))
    query = SpawnAgentQuery(caller=str(ROOT), model="m", label="remote-worker", machine="air")
    result = await host.service.spawn_agent(query, caller)
    assert result == SpawnAgentResult(
        alias=601,
        uuid=str(child_uuid),
        harness=None,
        model="m",
        machine="air",
    )
    assert calls.spawned_external[-1][0] == ROOT
    assert calls.spawned_external[-1][1] == "air"
    assert calls.spawned_external[-1][2].machine == "air"

    missing_uuid = capability_host(
        tmp_path / "missing-uuid",
        peer=RecordedPeer(
            births=RecordedBirths(machines={None: "mini", "air": "air"}),
            calls=RecordedCalls(spawn_alias=602),
        ),
    )
    assert (await missing_uuid.service.spawn_agent(query, caller)).uuid is None
    with pytest.raises(PermissionError, match="verified caller"):
        _ = await host.service.spawn_agent(query, ExternalCaller(None))
    no_births = capability_host(tmp_path / "no-births-external")
    with pytest.raises(RuntimeError, match="Agent spawning is not configured"):
        _ = await no_births.service.spawn_agent(query, caller)


def test_spawn_agent_result_rejects_invalid_harness_and_model() -> None:
    with pytest.raises(ValidationError, match="harness"):
        _ = SpawnAgentResult.model_validate(
            {"alias": 1, "uuid": None, "harness": "bogus", "model": "m", "machine": "mini"}
        )
    with pytest.raises(ValidationError, match="model"):
        _ = SpawnAgentResult.model_validate(
            {"alias": 1, "uuid": None, "harness": None, "model": " ", "machine": "mini"}
        )


async def test_sdk_interrupt_uses_the_agent_peer_call_with_its_claim(tmp_path: Path) -> None:
    claims: list[object] = []
    calls = RecordedCalls(interrupted=True)
    host = capability_host(tmp_path, peer=RecordedPeer(calls=calls))
    caller = _agent_caller(ROOT, claim=claims.append)
    assert (
        await host.service.interrupt_agent(405, caller, message="stop", operation_key="int-op")
        is True
    )
    assert calls.requests == [
        (ROOT, ROOT, InterruptAgent(target=ROOT, message="stop", operation_key="int-op"))
    ]
    assert len(claims) == 1
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await host.service.interrupt_agent(999, caller, message="stop", operation_key="int-op")
    no_calls = capability_host(tmp_path / "no-calls")
    with pytest.raises(NotCurrentHostError, match="peer agent calls"):
        _ = await no_calls.service.interrupt_agent(
            405, _agent_caller(ROOT), message="stop", operation_key="int-op"
        )


async def test_external_interrupt_runs_the_local_message_and_cancel_paths(
    tmp_path: Path,
) -> None:
    host = capability_host(tmp_path / "message")
    host.peer.turns.active_turns[ROOT] = "harness-started"
    host.peer.turns.stopped_inbox = 12
    result = await host.service.interrupt_agent(
        405, ExternalCaller(None), message="stop", operation_key="int-1"
    )
    assert result == InterruptAgentResult(
        uuid=str(ROOT), alias=405, label=None, interrupted=True, inbox_id=12
    )
    request, selected = host.peer.turns.interrupts[0]
    digest = sha256(b"int-1").hexdigest()
    assert request.agent == ROOT
    assert request.principal == EXTERNAL_MCP_PRINCIPAL
    assert request.operation_key == OperationKey(f"ext-interrupt:{digest}")
    assert (request.kind, request.content, selected) == ("chat", "stop", "harness-started")

    allocated = UUID("0190a000-0000-7000-8000-000000000900")
    generated = capability_host(
        tmp_path / "generated", peer=RecordedPeer(allocate_uuid=lambda: allocated)
    )
    generated.peer.turns.active_turns[ROOT] = "local-turn"
    _ = await generated.service.interrupt_agent(
        405, ExternalCaller(None), message="stop", operation_key=None
    )
    generated_request, _ = generated.peer.turns.interrupts[0]
    op_key = f"ext-int:{allocated}"
    assert generated_request.operation_key == OperationKey(
        f"ext-interrupt:{sha256(op_key.encode()).hexdigest()}"
    )

    idle = capability_host(tmp_path / "idle")
    no_turn = await idle.service.interrupt_agent(
        405, ExternalCaller(None), message=None, operation_key=None
    )
    assert no_turn == InterruptAgentResult(
        uuid=str(ROOT), alias=405, label=None, interrupted=False, inbox_id=None
    )
    assert idle.peer.turns.interrupts == []

    running = capability_host(tmp_path / "running")
    running.peer.turns.active_turns[ROOT] = "local-turn"
    running.peer.turns.active_inboxes[ROOT] = 5
    canceled = await running.service.interrupt_agent(
        405, ExternalCaller(None), message=None, operation_key=None
    )
    assert canceled == InterruptAgentResult(
        uuid=str(ROOT), alias=405, label=None, interrupted=True, inbox_id=5
    )
    assert running.peer.turns.canceled == [(ROOT, "local-turn")]


async def test_external_interrupt_calls_a_remote_peer_without_fabricating_a_reason(
    tmp_path: Path,
) -> None:
    calls = RecordedCalls(interrupted=True)
    host = capability_host(tmp_path, peer=RecordedPeer(calls=calls))
    result = await host.service.interrupt_agent(
        407, ExternalCaller(None), message=None, operation_key=None
    )
    assert result == InterruptAgentResult(
        uuid=str(GRANDCHILD), alias=407, label=None, interrupted=True, inbox_id=None
    )
    assert calls.interrupt_requests == [(None, GRANDCHILD, None, None)]
    _ = await host.service.interrupt_agent(
        407, ExternalCaller(None), message="  stop now  ", operation_key="remote-int"
    )
    assert calls.interrupt_requests[-1] == (None, GRANDCHILD, "stop now", "remote-int")
    with pytest.raises(LookupError, match="Unknown agent: 999"):
        _ = await host.service.interrupt_agent(
            999, ExternalCaller(None), message=None, operation_key=None
        )
    missing = capability_host(tmp_path / "missing")
    with pytest.raises(RuntimeError, match="Cannot interrupt remote agent on air"):
        _ = await missing.service.interrupt_agent(
            407, ExternalCaller(None), message=None, operation_key=None
        )


async def test_alias_matching_same_uuid_locally_and_on_peer_resolves_to_peer(
    tmp_path: Path,
) -> None:
    calls = RecordedCalls(status="running")
    peer_row = RosterAgent(
        agent=ROOT,
        harness=Harness.ANTIGRAVITY.value,
        node="air",
        display_to_user=False,
        alias=405,
        label="memory-arbiter",
    )
    host = capability_host(
        tmp_path,
        peer=RecordedPeer(calls=calls, directory=RecordedDirectory((peer_row,))),
    )
    resolved = await host.service.resolve_agent(405)
    assert resolved == ROOT
    status = await host.service.read_peer_status(405, ExternalCaller(None))
    assert status == AgentStatusRow(
        uuid=str(ROOT),
        alias=405,
        label="memory-arbiter",
        status="running",
        working=True,
        active=True,
        liveness="working",
    )
    assert len(calls.requests) == 1 and calls.requests[0][:2] == (None, ROOT)


async def test_alias_matching_distinct_local_and_peer_uuids_stays_ambiguous(
    tmp_path: Path,
) -> None:
    peer_row = RosterAgent(
        agent=REMOTE,
        harness=Harness.ANTIGRAVITY.value,
        node="air",
        display_to_user=False,
        alias=405,
        label="other-worker",
    )
    host = capability_host(
        tmp_path,
        peer=RecordedPeer(directory=RecordedDirectory((peer_row,))),
    )
    with pytest.raises(AmbiguousAgentAliasError) as exc_info:
        _ = await host.service.resolve_agent(405)
    assert exc_info.value.candidates == tuple(sorted((str(ROOT), str(REMOTE))))


def test_ambiguous_agent_alias_error_deduplicates_candidates() -> None:
    err = AmbiguousAgentAliasError(405, (str(ROOT), str(ROOT)))
    assert err.candidates == (str(ROOT),)
