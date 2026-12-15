import asyncio
import multiprocessing
import operator
import os
import sqlite3
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Annotated, TypedDict
from uuid import UUID

import pytest
from langchain_core.messages import AIMessage, AnyMessage
from langchain_core.runnables import RunnableConfig
from langgraph.channels import DeltaChannel
from langgraph.checkpoint.base import (
    ChannelVersions,
    CheckpointMetadata,
    CheckpointTuple,
    empty_checkpoint,
)
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from agent.runtime.native.seal import with_final_checkpoint_writes
from agent.runtime.native.sqlite_checkpoint import (
    InvalidNativeCheckpointError,
    ensure_native_checkpoint_schema,
    read_native_checkpoint,
)
from agent.runtime.native.sqlite_saver import SQLiteCheckpointAccess, SQLiteNativeSaver
from base.agents.history.delta_read_compat import as_messages, bind_checkpoint_incarnation
from base.agents.messages.guard import guarded_delta_reducer
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    signed_membership,
    signed_origin,
    verify_document,
)
from base.db.sqlite.write import read_transaction, write_transaction
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RuntimeIncarnation,
    RuntimeWriteLease,
    StaleIncarnationError,
)

_THREAD = "7"
_CONFIG: RunnableConfig = {"configurable": {"thread_id": _THREAD, "checkpoint_ns": ""}}
_METADATA: CheckpointMetadata = {"source": "loop", "step": 1, "parents": {}}
_ORIGINAL = RuntimeIncarnation(
    7,
    UUID(int=1),
    UUID(int=2),
    RuntimeWriteLease(UUID(int=3), "laptop-air", "meiva", 1, None, 1),
)
_SCOPE = AgentAuthorityStore(CLUSTER, AGENT, "laptop-air")
_CHILD_EXIT = 73


def _write(database: Path):
    return write_transaction(database, darwin=False, timeout_s=3)


def _setup(database: Path) -> None:
    with _write(database) as conn:
        _SCOPE.create_schema(conn)
        _SCOPE.activate(
            conn, trust=verify_document(signed_membership()), chain=(signed_origin("laptop-air"),)
        )
        ensure_native_checkpoint_schema(conn)
        _ = conn.execute("CREATE TABLE receipt_evidence (turn INTEGER PRIMARY KEY)")


def _required_original_writer(conn: sqlite3.Connection) -> None:
    authority = _SCOPE.read(conn)
    if not authority.writable or authority.placement.generation != 0:
        raise StaleIncarnationError("the original checkpoint owner cannot write")


def _saver(
    database: Path,
    *,
    settle: Callable[[sqlite3.Connection, str, CheckpointSeal], None] | None = None,
    incarnation: RuntimeIncarnation | None = None,
) -> SQLiteNativeSaver:
    return SQLiteNativeSaver(
        SQLiteCheckpointAccess(
            _THREAD,
            partial(read_transaction, database, timeout_s=3),
            partial(_write, database),
            _required_original_writer,
            settle,
            incarnation,
        )
    )


class _State(TypedDict, total=False):
    completed: Annotated[list[str], operator.add]
    messages: Annotated[list[AnyMessage], DeltaChannel(guarded_delta_reducer, snapshot_frequency=2)]


def _completed_first(checkpoint: CheckpointTuple) -> bool:
    for row in object_sequence(checkpoint.pending_writes or ()):
        match row:
            case (str(), "completed", ["first"]):
                return True
            case _:
                continue
    return False


def _graph(
    saver: SQLiteNativeSaver, counter: Path, *, crash: bool
) -> CompiledStateGraph[_State, None, _State, _State]:
    async def first(state: _State) -> _State:
        del state
        with counter.open("a") as handle:
            _ = handle.write("first\n")
        return {"completed": ["first"], "messages": [AIMessage(id="first", content="first")]}

    async def second(state: _State) -> _State:
        del state
        if crash:
            async with asyncio.timeout(10):
                while True:
                    row = await saver.aget_tuple(_CONFIG)
                    if row is not None and _completed_first(row):
                        os._exit(_CHILD_EXIT)
                    await asyncio.sleep(0)
        return {"completed": ["second"], "messages": [AIMessage(id="second", content="second")]}

    graph = StateGraph(_State)
    _ = graph.add_node("first", first)  # pyright: ignore[reportUnknownMemberType]
    _ = graph.add_node("second", second)  # pyright: ignore[reportUnknownMemberType]
    _ = graph.add_edge(START, "first").add_edge(START, "second")
    _ = graph.add_edge("first", END).add_edge("second", END)
    return graph.compile(checkpointer=saver)  # pyright: ignore[reportUnknownMemberType]


async def _drive(
    graph: CompiledStateGraph[_State, None, _State, _State], state: _State | None
) -> object:
    result: object = await graph.ainvoke(state, _CONFIG, durability="sync")  # pyright: ignore[reportUnknownMemberType]
    return result


def _crash_after_pending_write(database: Path, counter: Path) -> None:
    _ = asyncio.run(_drive(_graph(_saver(database), counter, crash=True), {"completed": []}))


async def test_new_process_resumes_lost_child_without_rerunning_completed_sibling(
    tmp_path: Path,
) -> None:
    database, counter = tmp_path / "agent.db", tmp_path / "completed.txt"
    _setup(database)
    child = multiprocessing.get_context("spawn").Process(
        target=_crash_after_pending_write, args=(database, counter)
    )
    child.start()
    try:
        await asyncio.to_thread(child.join, 15)
    finally:
        if child.is_alive():
            child.kill()
            await asyncio.to_thread(child.join)
    assert child.exitcode == _CHILD_EXIT
    with read_transaction(database, timeout_s=1) as conn:
        persisted = read_native_checkpoint(conn, thread_id=_THREAD)
        assert persisted is not None
        assert _completed_first(persisted)
    resumed = await _drive(_graph(_saver(database), counter, crash=False), None)
    assert is_object_dict(resumed) and resumed["completed"] == ["first", "second"]
    assert [message.id for message in as_messages(resumed["messages"])] == ["first", "second"]
    assert counter.read_text().splitlines() == ["first"]
    with read_transaction(database, timeout_s=1) as conn:
        final = read_native_checkpoint(conn, thread_id=_THREAD)
        assert final is not None
        messages = object_mapping(final.checkpoint["channel_values"])["messages"]
        assert [message.id for message in as_messages(messages)] == ["first", "second"]


def _record_receipt(conn: sqlite3.Connection, _checkpoint_id: str, seal: CheckpointSeal) -> None:
    _ = conn.execute("INSERT INTO receipt_evidence (turn) VALUES (?)", (seal.turn,))


def _fail_during_settlement(
    conn: sqlite3.Connection, checkpoint_id: str, seal: CheckpointSeal
) -> None:
    _record_receipt(conn, checkpoint_id, seal)
    raise ValueError("failed after staging receipt")


async def test_checkpoint_receipt_and_staged_pending_writes_roll_back_together(
    tmp_path: Path,
) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    graph_config = bind_checkpoint_incarnation(_CONFIG, _ORIGINAL)
    saver = _saver(database, settle=_fail_during_settlement, incarnation=_ORIGINAL)
    first = empty_checkpoint()
    with pytest.raises(StaleIncarnationError, match="original admission"):
        _ = await saver.aput(_CONFIG, first, _METADATA, {})
    parent = await saver.aput(graph_config, first, _METADATA, {})
    stage = with_final_checkpoint_writes(parent)
    seal = CheckpointSeal(agent_id=7, lease_id=UUID(int=3), turn=1, final=True, verdicts=())
    value = seal.model_dump(mode="json")
    last = empty_checkpoint()
    last["channel_values"][NATIVE_CHECKPOINT_CHANNEL] = value
    last["channel_versions"][NATIVE_CHECKPOINT_CHANNEL] = "1"
    versions: ChannelVersions = {NATIVE_CHECKPOINT_CHANNEL: "1"}
    await saver.aput_writes(stage, [(NATIVE_CHECKPOINT_CHANNEL, value)], "task")
    with pytest.raises(ValueError, match="failed after staging receipt"):
        _ = await saver.aput(stage, last, _METADATA, versions)
    with read_transaction(database, timeout_s=1) as conn:
        latest = read_native_checkpoint(conn, thread_id=_THREAD)
        assert latest is not None and latest.checkpoint["id"] == first["id"]
        assert not latest.pending_writes
        assert object_of(conn.execute("SELECT count(*) FROM receipt_evidence").fetchone) == (0,)
        assert object_of(conn.execute("SELECT count(*) FROM native_checkpoint_blobs").fetchone) == (
            0,
        )
    recovered = _saver(database, settle=_record_receipt, incarnation=_ORIGINAL)
    expected = await recovered.aput(stage, last, _METADATA, versions)
    assert await recovered.aput(parent, last, _METADATA, versions) == expected
    reloaded = await recovered.aget_tuple(expected)
    assert (
        reloaded is not None
        and object_mapping(reloaded.metadata)[NATIVE_CHECKPOINT_CHANNEL] == value
    )


async def test_rejected_parent_and_frozen_original_checkpoint_writer(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database)
    first = empty_checkpoint()
    bad: RunnableConfig = {"configurable": {"thread_id": _THREAD, "checkpoint_id": "000"}}
    with pytest.raises(InvalidNativeCheckpointError, match="missing checkpoint"):
        _ = await saver.aput(bad, first, _METADATA, {})
    parent = await saver.aput(_CONFIG, first, _METADATA, {})
    with _write(database) as conn:
        _SCOPE.freeze_for_transfer(conn)
    with pytest.raises(StaleIncarnationError):
        await saver.aput_writes(parent, [("some", "write")], "after-freeze")
    with pytest.raises(StaleIncarnationError):
        _ = await saver.aput(parent, empty_checkpoint(), _METADATA, {})
    latest = await saver.aget_tuple(_CONFIG)
    assert latest is not None and latest.checkpoint["id"] == first["id"]
    assert not latest.pending_writes


async def test_early_start_writes_commit_with_their_input_checkpoint(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database, incarnation=_ORIGINAL)
    source = with_final_checkpoint_writes(bind_checkpoint_incarnation(_CONFIG, _ORIGINAL))
    first = empty_checkpoint()
    target: RunnableConfig = {
        **source,
        "configurable": {**source.get("configurable", {}), "checkpoint_id": first["id"]},
    }
    writes = [("branch:to:claim", None)]
    with pytest.raises(InvalidNativeCheckpointError, match="missing checkpoint"):
        await saver.aput_writes(target, writes, "ordinary-step")
    await saver.aput_writes(target, writes, "start", f"~__pregel_pull, {START}")
    with read_transaction(database, timeout_s=1) as conn:
        assert conn.execute("SELECT count(*) FROM native_checkpoint_writes").fetchone() == (0,)
    with pytest.raises(ValueError, match="require their input checkpoint"):
        _ = await saver.aput(source, first, _METADATA, {})
    committed = await saver.aput(source, first, {**_METADATA, "source": "input"}, {})
    cold = _saver(database)
    saved = await cold.aget_tuple(committed)
    assert saved is not None
    assert saved.pending_writes == [("start", "branch:to:claim", None)]
