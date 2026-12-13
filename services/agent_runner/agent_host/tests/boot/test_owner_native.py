from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agent.graph.claim.node import claim_node
from agent.nodes import BEFORE_TURN, CLAIM
from agent.runtime.native.session import TurnCheckpoints
from agent.runtime.native.sqlite_checkpoint import read_native_checkpoint
from agent.runtime.native.sqlite_saver import SQLiteNativeSaver
from agent.runtime.native_contract import NativeStopAuthority, StallTiming
from agent.state import AgentState
from agent.turn.hosted import HOSTED_GRAPH_HOOKS
from base.agents.context import MeivaContext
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
    StopReceipt,
    StopRequest,
)
from base.native_process.turn_identity import HostedServiceResources, NativeTurn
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
        if binding.request.previous is not None:
            assert [message.id for message in state.messages if isinstance(message, AIMessage)] == [
                "native-reply-1"
            ]
        if fail_commit:
            _install_failure(binding.executor.writes)
        return {
            "halted": True,
            "messages": [
                AIMessage(
                    content=f"native reply {binding.attempt.row_id}",
                    id=f"native-reply-{binding.attempt.row_id}",
                )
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
        return None

    async def open_turn(number: int) -> NativeTurn:
        assert number == binding.turn
        lease = binding.incarnation.write_lease
        assert lease is not None
        return NativeTurn(
            binding.incarnation.agent_id,
            lease.id,
            number,
            no_stop,
            generation=binding.incarnation.generation,
        )

    async def unexpected_stall(_number: int, _timeout: float) -> StopRequest:
        raise AssertionError("the fixture graph should keep making progress")

    async def unexpected_stop_receipt(_receipt: StopReceipt, _first: StopRequest | None) -> None:
        raise AssertionError("the text fixture does not request a stop")

    saver = binding.open_saver()
    graph = _graph(binding, saver, fail_commit=fail_commit)
    resources = HostedServiceResources()
    clock = Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=_turn_time)
    context = MeivaContext(
        original_incarnation=binding.incarnation,
        claim_native_inbox=binding.claim_inbox,
        clock_factory=lambda: clock,
        event_publisher=MagicMock(),
        agent=fixture_slices(default_reader=defaults()),
        commands=CommandCatalog.system(skills=list, home=home),
        catalog=build_model_catalog(home=home),
        hosted_resources=await resources.turn(),
    )
    session = TurnCheckpoints(saver, graph, HOSTED_GRAPH_HOOKS).session(
        binding.incarnation.agent_id,
        context,
        StallTiming(0.05, 10.0, 1.0),
        stops=NativeStopAuthority(open_turn, unexpected_stall, unexpected_stop_receipt),
    )
    try:
        await session.start()
        async with aclosing(session.updates()) as updates:
            _ = await session.submit(1)
            observed = await anext(updates)
            assert observed.seal is not None and observed.seal.final
            completion = await session.reconcile(observed, planned_stop=False)
            assert not completion.crashed
    finally:
        _ = await session.close()
        await resources.aclose()


async def _assert_published(runner: OwnerTurnExecutor, settled: OwnerTurnRecord) -> None:
    assert settled.result is not None
    reply = f"native reply {settled.inbox_id}"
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

    def make_runner(writes: OwnerLocalWrites) -> OwnerTurnExecutor:
        async def execute(inbound: OwnerTurnInput) -> OwnerTurnResult:
            if failure == "generation":
                inbound = replace(inbound, generation=inbound.generation + 1)
            inbox_id = inbound.inbound.receipt.inbox_id
            attempt = ClaimAttempt(row_id=inbox_id, claimed_at=_turn_time())
            lease = RuntimeWriteLease(UUID(int=10 + inbox_id), "mini", "meiva", 1, None, 1)
            incarnation = RuntimeIncarnation(7, UUID(int=1), UUID(int=2), lease)
            binding = OwnerNativeTurn(runner, inbound, incarnation, attempt, turn=1)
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
