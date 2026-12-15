import asyncio
import multiprocessing
import os
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from hashlib import blake2s
from pathlib import Path
from threading import Lock
from typing import cast
from unittest.mock import MagicMock
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage
from langgraph.checkpoint.base import empty_checkpoint
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from agent.graph.claim.node import claim_node
from agent.nodes import BEFORE_TURN, CLAIM
from agent.runtime.control import ModelInterruptedError, interruptible_model, subscribe_interrupt
from agent.runtime.native.session import TurnCheckpoints
from agent.runtime.native.sqlite_checkpoint import (
    SQLiteCheckpointStore,
    ensure_native_checkpoint_schema,
    read_native_checkpoint,
)
from agent.runtime.native.sqlite_saver import SQLiteNativeSaver
from agent.runtime.native_contract import StallTiming
from agent.state import AgentState
from agent.turn.hosted import HOSTED_GRAPH_HOOKS
from base.agents.context import MeivaContext
from base.agents.inbox.owner_write import (
    InboundRequest,
    NotCurrentOwnerError,
    OperationKey,
    OriginPrincipal,
)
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
    RuntimeIncarnation,
    RuntimeWriteLease,
)
from base.native_process.turn_identity import HostedServiceResources
from base.packages.composer_commands import CommandCatalog
from base.packages.plugin_providers import build_model_catalog
from services.agent_runner.agent_host.invocation.owner_local import OwnerLocalNode, OwnerLocalWrites
from services.agent_runner.agent_host.invocation.owner_native import (
    OwnerNativeTurn,
    native_import_head_digest,
    read_native_owner_reply,
)
from services.agent_runner.agent_host.invocation.owner_turn import (
    OwnerTurnExecutor,
    OwnerTurnGenerationMismatchError,
)
from services.agent_runner.agent_host.invocation.owner_turn_types import (
    OwnerTurnFailure,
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


def _incarnation(inbox_id: int) -> RuntimeIncarnation:
    lease = RuntimeWriteLease(UUID(int=10 + inbox_id), "mini", "meiva", 1, None, 1)
    return RuntimeIncarnation(7, UUID(int=1), UUID(int=2), lease)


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
    binding: OwnerNativeTurn,
    saver: SQLiteNativeSaver,
    *,
    fail_commit: bool,
    respond_with: Callable[[MeivaContext], Awaitable[bool]] | None,
) -> CompiledStateGraph[AgentState, MeivaContext, AgentState, AgentState]:
    async def respond(state: AgentState, runtime: Runtime[MeivaContext]) -> dict[str, object]:
        assert state.messages and binding.request.inbound.content in state.messages[-1].text
        if binding.request.previous is not None:
            assert [message.id for message in state.messages if isinstance(message, AIMessage)] == [
                "native-reply-1"
            ]
        if fail_commit:
            _install_failure(binding.executor.writes)
        if respond_with is not None and not await respond_with(runtime.context):
            return {"halted": True, "messages": []}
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


async def _run_graph(
    binding: OwnerNativeTurn,
    *,
    fail_commit: bool = False,
    home: Path,
    respond_with: Callable[[MeivaContext], Awaitable[bool]] | None = None,
    runtime_now: Callable[[], datetime] = _turn_time,
) -> None:
    saver = binding.open_saver()
    graph = _graph(binding, saver, fail_commit=fail_commit, respond_with=respond_with)
    resources = HostedServiceResources()
    clock = Clock(ClockConfig("UTC", None, False), timers=SYSTEM_TIMERS, now=runtime_now)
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
        stops=binding.stop_authority(),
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
        OperationKey("node-send-v2:0190a000-0000-4550-8022-81ea408d6f6c"),
        "chat",
        "native chat",
    )
    receipt = host.accept(request).receipt

    def make_runner(writes: OwnerLocalWrites) -> OwnerTurnExecutor:
        async def execute(inbound: OwnerTurnInput) -> OwnerTurnResult:
            if failure == "generation":
                inbound = replace(inbound, generation=inbound.generation + 1)
            inbox_id = inbound.inbound.receipt.inbox_id
            binding = OwnerNativeTurn.admit(runner, inbound, incarnation=_incarnation(inbox_id))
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

    followup = replace(
        request,
        operation_key=OperationKey("node-send-v2:0190a000-0000-4840-8b4d-71db5a30c58f"),
        content="second chat",
    )
    accepted = reopened.writes.accept(followup).receipt
    continued = await reopened.run_next(AGENT)
    assert continued is not None and continued.inbox_id == accepted.inbox_id
    assert continued.status is OwnerTurnStatus.COMPLETED
    await _assert_published(reopened, continued)
    await _assert_published(reopened, settled)


async def _watch_model(ctx: MeivaContext, model: Awaitable[None], *, inbox_id: int) -> bool:
    async with subscribe_interrupt(None, 7, resources=ctx.hosted_resources, poll_s=0.01) as stop:
        try:
            await interruptible_model(model, stop)
        except ModelInterruptedError:
            request = stop.request
            assert request is not None
            assert request.lease_id == UUID(int=10 + inbox_id)
            assert request.generation == UUID(int=1)
            assert request.turn == 1 and request.source == "user"
            return False
    return True


def _submit_chat(host: OwnerLocalWrites, key: str) -> int:
    identifier = UUID(bytes=blake2s(key.encode(), digest_size=16).digest(), version=4)
    request = InboundRequest(
        AGENT,
        0,
        OriginPrincipal(f"operator:{CLUSTER}"),
        OperationKey(f"node-send-v2:{identifier}"),
        "chat",
        "native chat",
    )
    return host.accept(request).receipt.inbox_id


def _interrupt_outcome(host: OwnerLocalWrites, inbox_id: int) -> tuple[object, object]:
    with host.local_turn_transaction(AGENT, write=False) as (conn, _):
        row = object_of(
            conn.execute(
                "SELECT outcome, checkpoint_id FROM owner_native_stops "
                "WHERE inbox_id = ? AND kind = 'interrupt'",
                (inbox_id,),
            ).fetchone
        )
        match row:
            case (str() | None, str() | None):
                return cast(tuple[object, object], row)
            case _:
                raise AssertionError("owner cancellation never reached its Native journal")


def _assert_interrupt_checkpoint(
    host: OwnerLocalWrites, mode: str, checkpoint_id: str, settled: OwnerTurnRecord
) -> None:
    assert settled.status is OwnerTurnStatus.COMPLETED and settled.result is not None
    assert (settled.publication_id is None) == (mode == "stopped")
    with host.local_turn_transaction(AGENT, write=False) as (conn, _):
        checkpoint = read_native_checkpoint(conn, thread_id="7", checkpoint_id=checkpoint_id)
    assert checkpoint is not None
    seal = CheckpointSeal.model_validate(
        object_mapping(checkpoint.metadata)[NATIVE_CHECKPOINT_METADATA]
    )
    assert seal.final
    if mode == "stopped":
        assert len(seal.stop_receipts) == 1 and seal.stop_receipts[0].state == "stopped"
        assert seal.first_stop == seal.stop_receipts[0].request


@pytest.mark.parametrize("mode", ["stopped", "target_gone", "rollback", "hard_unwind"])
async def test_native_cancel_settlement_is_owned_by_the_checkpoint(
    tmp_path: Path, mode: str
) -> None:
    host = _host(tmp_path)
    host.activate(AGENT, (signed_origin(),))
    first = _submit_chat(host, "cancel-me")
    later = _submit_chat(host, "later-chat")
    started = asyncio.Event()
    finish = asyncio.Event()

    async def model() -> None:
        _ = started.set()
        _ = await finish.wait()

    async def respond(ctx: MeivaContext) -> bool:
        if mode == "hard_unwind":
            async with subscribe_interrupt(None, 7, resources=ctx.hosted_resources, poll_s=0.01):
                await model()
            raise AssertionError("the Native stall guard should unwind the graph")
        if mode == "target_gone":
            await model()
            return True
        return await _watch_model(ctx, model(), inbox_id=first)

    async def execute(request: OwnerTurnInput) -> OwnerTurnResult:
        binding = OwnerNativeTurn.admit(runner, request, incarnation=_incarnation(first))
        with pytest.raises(NotCurrentOwnerError, match="already has a Native admission"):
            _ = OwnerNativeTurn.admit(runner, request, incarnation=_incarnation(first))
        await _run_graph(
            binding,
            home=tmp_path,
            fail_commit=mode == "rollback",
            respond_with=respond,
            runtime_now=(
                (lambda: _turn_time() + timedelta(seconds=10))
                if mode == "hard_unwind"
                else _turn_time
            ),
        )
        record = runner.read(AGENT, first)
        assert record is not None and record.result is not None
        return record.result

    runner = OwnerTurnExecutor(host, execute, _turn_time, cooperative_cancel=lambda _: True)
    async with asyncio.TaskGroup() as tasks:
        active = tasks.create_task(runner.run_next(AGENT))
        _ = await asyncio.wait_for(started.wait(), timeout=8)
        with pytest.raises(OwnerTurnGenerationMismatchError):
            _ = runner.request_cancel(AGENT, first, generation=1)
        with pytest.raises(LookupError):
            _ = runner.request_cancel(AGENT, later, generation=0)
        asked = runner.request_cancel(AGENT, first, generation=0)
        assert asked.cancel_requested and runner.request_cancel(AGENT, first, generation=0) == asked
        if mode == "target_gone":
            _ = finish.set()
        settled = await asyncio.wait_for(asyncio.shield(active), timeout=8)

    cold = _host(tmp_path)
    state, checkpoint_id = _interrupt_outcome(cold, first)
    assert settled is not None and settled.cancel_requested
    if mode in {"rollback", "hard_unwind"}:
        assert (state, checkpoint_id) == ("stopped" if mode == "hard_unwind" else None, None)
        _assert_rollback(cold, settled, has_parent=True)
        return
    assert state == mode and isinstance(checkpoint_id, str)
    _assert_interrupt_checkpoint(cold, mode, checkpoint_id, settled)
    assert runner.request_cancel(AGENT, first, generation=0) == settled
    assert runner.read(AGENT, later) is None


def _crash_after_native_cancel(state: Path, inbox_id: int) -> None:
    async def run() -> None:
        started = asyncio.Event()
        host = _host(state)

        async def model() -> None:
            with (state / "synthetic-effect").open("a", encoding="utf-8") as effects:
                _ = effects.write("one invocation\n")
            _ = started.set()
            _ = await asyncio.Event().wait()

        async def respond(ctx: MeivaContext) -> bool:
            assert not await _watch_model(ctx, model(), inbox_id=inbox_id)
            os._exit(27)

        async def execute(request: OwnerTurnInput) -> OwnerTurnResult:
            binding = OwnerNativeTurn.admit(runner, request, incarnation=_incarnation(inbox_id))
            await _run_graph(binding, home=state, respond_with=respond)
            raise AssertionError("Native fixture process should exit before final checkpoint")

        runner = OwnerTurnExecutor(host, execute, _turn_time, cooperative_cancel=lambda _: True)
        async with asyncio.TaskGroup() as tasks:
            _ = tasks.create_task(runner.run_next(AGENT))
            _ = await asyncio.wait_for(started.wait(), timeout=8)
            assert runner.request_cancel(AGENT, inbox_id, generation=0).cancel_requested

    asyncio.run(run())


async def test_native_process_restart_keeps_unproved_work_fenced(tmp_path: Path) -> None:
    host = _host(tmp_path)
    host.activate(AGENT, (signed_origin(),))
    first = _submit_chat(host, "crash-turn")
    later = _submit_chat(host, "later-turn")
    child = multiprocessing.get_context("spawn").Process(
        target=_crash_after_native_cancel, args=(tmp_path, first)
    )
    child.start()
    try:
        await asyncio.to_thread(child.join, 15)
        assert child.exitcode == 27
    finally:
        if child.is_alive():
            child.terminate()
            await asyncio.to_thread(child.join, 5)
        child.close()

    async def must_not_replay(_request: OwnerTurnInput) -> OwnerTurnResult:
        pytest.fail("a new process cannot replay an unsettled Native turn")

    cold = _host(tmp_path)
    reopened = OwnerTurnExecutor(cold, must_not_replay, _turn_time)
    record = reopened.recover(AGENT)
    assert record is not None and record.cancel_requested
    assert record.failure_reason is OwnerTurnFailure.DAEMON_RESTART
    assert record.status is OwnerTurnStatus.RECONCILIATION_REQUIRED
    assert _interrupt_outcome(cold, first) == (None, None)
    with pytest.raises(ValueError, match="requires checkpoint reconciliation"):
        _ = reopened.reconcile(AGENT, first, proven_outcome=OwnerTurnFailure.NOT_SUBMITTED)
    assert await reopened.run_next(AGENT) is None
    assert reopened.read(AGENT, later) is None
    assert (tmp_path / "synthetic-effect").read_text(encoding="utf-8") == "one invocation\n"


@pytest.mark.parametrize("state", ["idle", "active", "pending", "wrong_head", "legacy_owner_exit"])
def test_import_resume_requires_matching_idle_head(tmp_path: Path, state: str) -> None:
    host = _host(tmp_path)
    host.activate(AGENT, (signed_origin(),))
    checkpoint = empty_checkpoint()
    checkpoint["v"] = 3
    checkpoint["channel_values"] = {"halted": True, "turn_active": state == "active"}
    if state == "legacy_owner_exit":
        checkpoint["v"] = 4
        checkpoint["channel_values"] = {
            "halted": False,
            "turn_active": True,
            "exit_requested": True,
            "restart_requested": False,
            "turn_idle": False,
            "interrupted_by_restart": False,
        }
    point = checkpoint["id"]
    with host.local_turn_transaction(AGENT, write=True) as (conn, _):
        ensure_native_checkpoint_schema(conn)
        store = SQLiteCheckpointStore(conn, None)
        saved, _ = store.write_checkpoint(
            {"configurable": {"thread_id": "7", "checkpoint_ns": ""}},
            checkpoint,
            {"source": "loop", "step": 1},
            {},
        )
        if state == "pending":
            store.put_writes(saved, [("turn_active", True)], "legacy-task")

    with host.local_turn_transaction(AGENT, write=False) as (conn, _):
        if state == "idle":
            digest = native_import_head_digest(conn, 7, point)
            assert len(digest) == 64
            assert native_import_head_digest(conn, 7, point) == digest
        elif state == "wrong_head":
            with pytest.raises(ValueError, match="verified cut"):
                _ = native_import_head_digest(conn, 7, "different")
        else:
            with pytest.raises(ValueError, match="settled idle checkpoint"):
                _ = native_import_head_digest(conn, 7, point)
