"""Managed host state and durable Codex record fixtures."""

import json
import time
from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.clock import Clock
from base.clock.tests.fakes import system_clock
from base.lm.pricing import PriceBook
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
    PreviousTurn,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.fleet_aliases import (
    FleetAliasStore,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.registry.host_registry import (
    HostRegistry,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_driver import HostDrivers
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def seeded_registry(home: Path, *agents: AgentConfig) -> HostRegistry:
    """A new home's registry with these Agents, as a running Host holds it."""
    registry = HostRegistry(home.resolve(), darwin=False, now=system_clock().now)
    registry.seed(source_sha256="0" * 64, agents=agents)
    registry.load()
    return registry


def fleet_store(writes: HostLocalWrites, *known: tuple[UUID, int]) -> FleetAliasStore:
    """This host's alias store, holding the `known` settled aliases."""
    node = writes.node
    store = FleetAliasStore(
        node.host_db, node.local_node, darwin=False, timeout_s=2, clock=time.time
    )
    store.record(dict(known))
    return store


def harness_turn(fact: object, previous: PreviousTurn | None = None) -> HarnessTurn:

    if not isinstance(fact, HostInboundFact):
        raise TypeError("fact")
    return HarnessTurn(
        key=fact.receipt.inbox_operation_id,
        members=(fact,),
        previous=previous,
    )


async def complete_codex(home: Path, writes: HostLocalWrites) -> ProjectedTurnResult:
    session, turn = str(UUID(int=10)), str(UUID(int=11))
    clock = system_clock()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        initial = read_inbound_fact(conn, AGENT, 1)
    assert initial is not None
    operation_id = initial.receipt.inbox_operation_id

    path = home / "sessions/2026/12/12" / f"rollout-fixture-{session}.jsonl"
    path.parent.mkdir(parents=True)
    scope = {"thread_id": session, "turn_id": turn}
    item_time = {"started_at_ms": 1797033600000, "completed_at_ms": 1797033600001}
    message_items = (
        {
            "type": "UserMessage",
            "id": "input",
            "client_id": operation_id,
            "content": [{"type": "text", "text": "old request"}],
        },
        {"type": "Extension", "kind": "web.search", "id": "search", "query": "internal"},
        {
            "type": "AgentMessage",
            "id": "reply",
            "phase": "final_answer",
            "content": [{"type": "Text", "text": "old answer"}],
        },
    )
    payloads = (
        {
            "type": "task_started",
            "root_turn_id": turn,
            "turn_id": turn,
            "turn_attribution": {
                "turn_id": turn,
                "root_turn_id": turn,
                "parent_turn_id": None,
                "turn_trigger": None,
            },
        },
        *({"type": "item_completed", **scope, **item_time, "item": item} for item in message_items),
        {
            "type": "task_complete",
            "root_turn_id": turn,
            "turn_id": turn,
            "last_agent_message": "old answer",
        },
    )
    rows = [
        {"type": "session_meta", "payload": {"id": session}},
        *({"type": "event_msg", "payload": row} for row in payloads),
    ]
    _ = path.write_text(
        "".join(json.dumps({**row, "timestamp": "2026-12-12T00:00:00Z"}) + "\n" for row in rows)
    )
    observation = TurnObservation(
        ProjectedTurnResult(harness="codex", session_id=session, provider_turn_id=turn),
        ProjectedTurnStatus.COMPLETED,
        (operation_id,),
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            observation,
            profile=RecordProfile("codex", provider_home=home, workspace=home),
            now=clock.now(),
            has_reply=True,
            reply_mode="prefix",
        )
    return observation.result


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
    record_hosted(writes.node.host_db, AGENT)
    return writes


def submit_chat(writes: HostLocalWrites, content: str) -> int:
    key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{key}"),
            InboxKind.USER,
            content,
        )
    ).receipt.inbox_id


def fixed_now() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def external_driver(
    writes: HostLocalWrites,
    clock: Clock,
    adapter: HostHarnessAdapter,
    profile: HostHarnessConfig,
    *,
    prices: PriceBook | None = None,
) -> HostDrivers:
    from base.lm.pricing.archive import load_price_book
    from meiva_meta_harness.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
    from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
        AgentConfig,
        HostConfig,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
        RuntimeHarnesses,
        RuntimeStore,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_driver import (
        HostDrivers,
    )

    entry = AgentConfig(
        agent=AGENT,
        workspace=profile.workspace,
        activate=True,
        harness=profile.harness,
    )
    config = HostConfig(
        node=writes.node.local_node,
        cluster=writes.node.cluster_id,
        agents=[entry],
        claude=profile.executable,
        codex=profile.executable,
        antigravity=profile.executable,
        port=1,
    )
    runtime = RuntimeHarnesses(
        RuntimeStore(writes, config, {AGENT: entry}),
        adapter,
        {AGENT: profile},
        lambda _: profile,
        lambda mapping: HostHarnessAdapter(
            mapping, writes, clock=clock, input_context=input_context(writes, clock)
        ),
        clock,
    )
    meiva = MeivaHarnessSessions(
        lambda _: None, writes, clock=clock, input_context=input_context(writes, clock)
    )
    return HostDrivers(
        writes,
        runtime,
        meiva,
        RecordedCallBooks(writes, prices or load_price_book(), booked_from=_EPOCH),
        lambda _agent, _harness: RecordProfile(
            profile.harness.value, provider_home=profile.provider_home, workspace=profile.workspace
        ),
    )
