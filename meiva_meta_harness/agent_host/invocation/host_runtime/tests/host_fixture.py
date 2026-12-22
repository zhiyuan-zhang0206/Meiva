"""Managed host state and durable Codex record fixtures."""

import json
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.clock import Clock
from base.clock.tests.fakes import system_clock
from base.lm.pricing import PriceBook
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
    PreviousTurn,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_db.agent_numbers import AgentNumbers
from meiva_meta_harness.agent_host.invocation.host_runtime.sdk.host_sdk import HostSDKServer
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_driver import HostDrivers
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
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact, read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER


def agent_numbers(writes: HostLocalWrites, *known: tuple[UUID, int]) -> AgentNumbers:
    numbers = AgentNumbers.load(writes.node.host_db, darwin=False, timeout_s=2)
    for agent, number in known:
        numbers.learn(agent, number)
    return numbers


def register_harness_process(
    sdk: HostSDKServer,
    claim: HarnessTurn,
    home: Path,
    pid: int,
    *,
    disabled: tuple[str, ...] = (),
) -> AbstractContextManager[None]:
    return sdk.register_harness_process(claim.agent, home, pid, disabled=disabled)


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
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def submit_chat(writes: HostLocalWrites, content: str) -> int:
    key = UUID(bytes=blake2s(content.encode(), digest_size=16).digest(), version=4)
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{key}"),
            "chat",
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
    from meiva_meta_harness.agent_host.invocation.external.meiva_harness import MeivaHarnessSessions
    from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
        AgentConfig,
        HostConfig,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.runtime_overrides import (
        RuntimeHarnesses,
        RuntimeStore,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.usage_ledger import (
        default_price_book,
    )
    from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_driver import (
        HostDrivers,
    )

    entry = AgentConfig(
        agent=AGENT,
        host_node=writes.node.local_node,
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
        RuntimeStore(writes, config),
        adapter,
        {AGENT: profile},
        lambda _: profile,
        lambda mapping: HostHarnessAdapter(mapping, writes, clock=clock),
        clock,
    )
    meiva = MeivaHarnessSessions(lambda _: None, writes, clock=clock)
    return HostDrivers(
        writes,
        runtime,
        meiva,
        prices or default_price_book(),
        lambda _agent, _harness: RecordProfile(
            profile.harness.value, provider_home=profile.provider_home, workspace=profile.workspace
        ),
    )
