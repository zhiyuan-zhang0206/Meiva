from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agent.graph.claim.node import claim_node
from agent.nodes import BEFORE_TURN, CLAIM
from agent.runtime.native.seal import with_final_checkpoint_writes
from agent.runtime.native.sqlite_checkpoint import read_native_checkpoint
from agent.runtime.native.sqlite_saver import SQLiteNativeSaver
from agent.state import AgentState
from base.agents.context import MeivaContext
from base.agents.history.delta_read_compat import bind_checkpoint_incarnation
from base.agents.inbox.owner_write import InboundRequest, OperationKey, OriginPrincipal
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.cluster.authority.peer_contract.membership_store import MembershipLog
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.config.tests.configuration import defaults, fixture_slices
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    NATIVE_CHECKPOINT_METADATA,
    CheckpointSeal,
    ClaimAttempt,
    RuntimeIncarnation,
    RuntimeWriteLease,
    StopRequest,
)
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from base.packages.composer_commands import CommandCatalog
from base.packages.plugin_providers import build_model_catalog
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_native import (
    OwnerNativeTurn,
    read_native_owner_reply,
)
from services.agent_runner.agent_host.invocation.owner_turn import OwnerTurnExecutor
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnInput,
    OwnerTurnRecord,
    OwnerTurnResult,
    OwnerTurnStatus,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _host(state: Path) -> OwnerLocalWrites:
    (state / str(AGENT)).mkdir(parents=True, exist_ok=True)
    genesis = signed_membership()
    trust = verify_document(genesis)
    node = OwnerLocalNode(
        state,
        state / "node.db",
        MembershipLog(CLUSTER, trust.operator_key, trust.revision.digest),
        "mini",
        darwin=False,
        timeout_s=3,
        commit_gate=Lock(),
    )
    host = OwnerLocalWrites(node, lambda _principal, agent: agent == AGENT, _Wake())
    host.append_membership(genesis)
    return host


def _turn_time() -> datetime:
    return datetime(2026, 12, 13, tzinfo=UTC)


def _install_failure(host: OwnerLocalWrites) -> None:
    with host.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("""CREATE TRIGGER refuse_native_reply BEFORE UPDATE ON owner_turns
             WHEN NEW.status = 'completed' BEGIN SELECT RAISE(ABORT, 'refused'); END""")


def _assert_rollback(host: OwnerLocalWrites, settled: OwnerTurnRecord, *, has_parent: bool) -> None:
    assert settled.status is OwnerTurnStatus.RECONCILIATION_REQUIRED
    with host.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert object_of(conn.execute("SELECT count(*) FROM agent_publications").fetchone) == (0,)
        if has_parent:
            anchored = read_native_checkpoint(conn, thread_id="7")
            assert anchored is not None
            evidence = object_mapping(anchored.metadata).get(NATIVE_CHECKPOINT_METADATA)
            assert evidence is None or not CheckpointSeal.model_validate(evidence).final
            for pending in object_sequence(anchored.pending_writes or ()):
                assert isinstance(pending, tuple)
                _, channel, value = cast(tuple[object, ...], pending)
                if channel == NATIVE_CHECKPOINT_CHANNEL:
                    assert not CheckpointSeal.model_validate(value).final


def _graph(
    binding: OwnerNativeTurn, saver: SQLiteNativeSaver, *, fail_commit: bool
) -> CompiledStateGraph[AgentState, MeivaContext, AgentState, AgentState]:
    async def respond(state: AgentState) -> dict[str, object]:
        assert state.messages and binding.request.inbound.content in state.messages[-1].text
        if binding.turn > 1:
            assert [message.id for message in state.messages if isinstance(message, AIMessage)] == [
                "native-reply-1"
            ]
        if fail_commit:
            _install_failure(binding.executor.writes)
        return {
            "halted": True,
            "messages": [
                AIMessage(content=f"native reply {binding.turn}", id=f"native-reply-{binding.turn}")
            ],
        }

    graph = StateGraph(AgentState, context_schema=MeivaContext)
    _ = graph.add_node(  # pyright: ignore[reportUnknownMemberType]
        CLAIM,
        claim_node,  # pyright: ignore[reportArgumentType]
        destinations=(BEFORE_TURN, END),
    )
    _ = graph.add_node(BEFORE_TURN, respond)  # pyright: ignore[reportUnknownMemberType]
    _ = graph.add_edge(START, CLAIM).add_edge(BEFORE_TURN, CLAIM)
    return graph.compile(checkpointer=saver)  # pyright: ignore[reportUnknownMemberType]


async def _run_graph(binding: OwnerNativeTurn, *, fail_commit: bool, home: Path) -> None:
    async def no_stop(_reason: str | None) -> StopRequest | None:
        raise AssertionError("the text-only owner admission should not poll for lifecycle stops")

    lease = binding.incarnation.write_lease
    assert lease is not None
    turn = NativeTurn(
        binding.incarnation.agent_id,
        lease.id,
        binding.turn,
        no_stop,
        generation=binding.incarnation.generation,
    )
    config: RunnableConfig = {"configurable": {"thread_id": "7", "checkpoint_ns": ""}}
    config = with_final_checkpoint_writes(bind_checkpoint_incarnation(config, binding.incarnation))
    clock = Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=_turn_time)
    context = MeivaContext(
        claim_native_inbox=binding.claim_inbox,
        clock_factory=lambda: clock,
        event_publisher=MagicMock(),
        agent=fixture_slices(default_reader=defaults()),
        commands=CommandCatalog.system(skills=list, home=home),
        catalog=build_model_catalog(home=home),
        hosted_resources=HostedTurnResources(native_turn=turn),
    )
    graph = _graph(binding, binding.open_saver(), fail_commit=fail_commit)
    _ = await graph.ainvoke(  # pyright: ignore[reportUnknownMemberType]
        {"halted": True},  # pyright: ignore[reportArgumentType]
        config,
        context=context,
        durability="sync",
    )


async def _assert_published(runner: OwnerTurnExecutor, settled: OwnerTurnRecord) -> None:
    assert settled.result is not None
    reply = f"native reply {settled.result.provider_turn_id}"
    assert await runner.read_reply(AGENT, settled.inbox_id) == reply
    assert settled.publication_id is not None
    with runner.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        row = object_of(
            conn.execute(
                "SELECT content, runtime_source_key FROM agent_publications WHERE id = ?",
                (settled.publication_id,),
            ).fetchone
        )
    match row:
        case (None, bytes() as source):
            assert await runner.read_publication_reply(AGENT, source) == reply
        case _:
            raise AssertionError("expected checkpoint-backed publication reference")


@pytest.mark.parametrize("failure", ["none", "after_commit", "during_commit", "generation"])
async def test_native_checkpoint_and_owner_timeline_settle_together(
    tmp_path: Path, failure: str
) -> None:
    host = _host(tmp_path)
    host.activate(AGENT, (signed_origin(),))
    request = InboundRequest(
        AGENT,
        0,
        OriginPrincipal(f"operator:{CLUSTER}"),
        OperationKey("chat-key"),
        "chat",
        "native chat",
    )
    receipt = host.accept(request).receipt
    lease = RuntimeWriteLease(UUID(int=3), "mini", "meiva", 1, None, 1)
    incarnation = RuntimeIncarnation(7, UUID(int=1), UUID(int=2), lease)

    def make_runner(writes: OwnerLocalWrites) -> OwnerTurnExecutor:
        async def execute(inbound: OwnerTurnInput) -> OwnerTurnResult:
            if failure == "generation":
                inbound = replace(inbound, generation=inbound.generation + 1)
            inbox_id = inbound.inbound.receipt.inbox_id
            attempt = ClaimAttempt(row_id=inbox_id, claimed_at=_turn_time())
            turn = 1 if inbound.previous is None else int(inbound.previous.provider_turn_id) + 1
            binding = OwnerNativeTurn(runner, inbound, incarnation, attempt, turn)
            await _run_graph(binding, fail_commit=failure == "during_commit", home=tmp_path)
            if failure == "after_commit":
                raise RuntimeError("completion notification lost")
            completed = runner.read(AGENT, inbox_id)
            assert completed is not None and completed.result is not None
            return completed.result

        async def read_reply(agent: UUID, result: OwnerTurnResult) -> str:
            return read_native_owner_reply(writes, agent, result)

        runner = OwnerTurnExecutor(writes, execute, _turn_time, read_reply)
        return runner

    runner = make_runner(host)
    settled = await runner.run_next(AGENT)
    assert settled is not None
    if failure in {"during_commit", "generation"}:
        _assert_rollback(host, settled, has_parent=failure == "during_commit")
        return
    assert settled.status is OwnerTurnStatus.COMPLETED
    reopened = make_runner(_host(tmp_path))
    assert reopened.recover(AGENT) is None and reopened.read(AGENT, receipt.inbox_id) == settled
    assert reopened.writes.accept(request).receipt == receipt
    assert await reopened.run_next(AGENT) is None
    await _assert_published(reopened, settled)

    followup = replace(request, operation_key=OperationKey("chat-key-2"), content="second chat")
    accepted = reopened.writes.accept(followup).receipt
    continued = await reopened.run_next(AGENT)
    assert continued is not None and continued.inbox_id == accepted.inbox_id
    assert continued.status is OwnerTurnStatus.COMPLETED
    await _assert_published(reopened, continued)
    await _assert_published(reopened, settled)
