import asyncio
import multiprocessing
import operator
import os
import random
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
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
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
)
from langgraph.checkpoint.base.id import uuid6
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from base.agents.messages.inbound import InterruptReason
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of, object_sequence
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RuntimeIncarnation,
    StopReceipt,
    StopRequest,
)
from meiva_harness.agent.runtime.meiva_harness.checkpoint_messages import (
    bind_checkpoint_incarnation,
)
from meiva_harness.agent.runtime.meiva_harness.seal import with_final_checkpoint_writes
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    InvalidMeivaHarnessCheckpointError,
    as_messages,
    read_meiva_harness_checkpoint,
)
from meiva_harness.agent.runtime.meiva_harness.sqlite_saver import (
    SQLiteCheckpointAccess,
    SQLiteMeivaHarnessSaver,
)
from meiva_harness.agent.runtime.meiva_harness.turn import meiva_harness_checkpoint_config
from meiva_harness.messages.guard import guarded_delta_reducer
from meiva_harness.storage.schema import MEIVA_HARNESS_DB

_THREAD = "7"
_CONFIG: RunnableConfig = {"configurable": {"thread_id": _THREAD, "checkpoint_ns": ""}}
_METADATA: CheckpointMetadata = {"source": "loop", "step": 1, "parents": {}}
_ORIGINAL = RuntimeIncarnation(UUID(int=1), UUID(int=2))
_CHILD_EXIT = 73


def _empty_v4_checkpoint() -> Checkpoint:
    return Checkpoint(
        v=4,
        id=str(uuid6(clock_seq=-2)),
        ts="2026-12-20T00:00:00+00:00",
        channel_values={},
        channel_versions={},
        versions_seen={},
        updated_channels=None,
    )


def _write(database: Path):
    return MEIVA_HARNESS_DB.write(database, darwin=False, timeout_s=3)


def _setup(database: Path) -> None:
    MEIVA_HARNESS_DB.ensure(database, darwin=False, timeout_s=3)
    with _write(database) as conn:
        _ = conn.execute("CREATE TABLE receipt_evidence (turn INTEGER PRIMARY KEY)")


def _require_write_transaction(conn: sqlite3.Connection) -> None:
    assert conn.in_transaction


def _saver(
    database: Path,
    *,
    settle: Callable[[sqlite3.Connection, str, CheckpointSeal], None] | None = None,
    rng: random.Random | None = None,
) -> SQLiteMeivaHarnessSaver:
    return SQLiteMeivaHarnessSaver(
        SQLiteCheckpointAccess(
            _THREAD,
            partial(MEIVA_HARNESS_DB.read, database, timeout_s=3),
            partial(_write, database),
            _require_write_transaction,
            settle,
        ),
        rng=random.Random(0) if rng is None else rng,  # noqa: S311 — deterministic test seed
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
    saver: SQLiteMeivaHarnessSaver, counter: Path, *, crash: bool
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
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        persisted = read_meiva_harness_checkpoint(conn, thread_id=_THREAD)
        assert persisted is not None
        assert _completed_first(persisted)
    resumed = await _drive(_graph(_saver(database), counter, crash=False), None)
    assert is_object_dict(resumed) and resumed["completed"] == ["first", "second"]
    assert [message.id for message in as_messages(resumed["messages"])] == ["first", "second"]
    assert counter.read_text().splitlines() == ["first"]
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        final = read_meiva_harness_checkpoint(conn, thread_id=_THREAD)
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
    saver = _saver(database, settle=_fail_during_settlement)
    first = _empty_v4_checkpoint()
    parent = await saver.aput(graph_config, first, _METADATA, {})
    stage = with_final_checkpoint_writes(parent)
    seal = CheckpointSeal(turn=1, final=True, verdicts=())
    value = seal.model_dump(mode="json")
    last = _empty_v4_checkpoint()
    last["channel_values"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = value
    last["channel_versions"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = "1"
    versions: ChannelVersions = {MEIVA_HARNESS_CHECKPOINT_CHANNEL: "1"}
    await saver.aput_writes(stage, [(MEIVA_HARNESS_CHECKPOINT_CHANNEL, value)], "task")
    with pytest.raises(ValueError, match="failed after staging receipt"):
        _ = await saver.aput(stage, last, _METADATA, versions)
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        latest = read_meiva_harness_checkpoint(conn, thread_id=_THREAD)
        assert latest is not None and latest.checkpoint["id"] == first["id"]
        assert not latest.pending_writes
        assert object_of(conn.execute("SELECT count() FROM receipt_evidence").fetchone) == (0,)
        assert object_of(
            conn.execute("SELECT count() FROM meiva_harness_checkpoint_blobs").fetchone
        ) == (0,)
    recovered = _saver(database, settle=_record_receipt)
    expected = await recovered.aput(stage, last, _METADATA, versions)
    assert await recovered.aput(parent, last, _METADATA, versions) == expected
    reloaded = await recovered.aget_tuple(expected)
    assert (
        reloaded is not None
        and object_mapping(reloaded.metadata)[MEIVA_HARNESS_CHECKPOINT_CHANNEL] == value
    )


async def test_final_settlement_requires_staged_writes(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database, settle=_record_receipt)
    graph_config = bind_checkpoint_incarnation(_CONFIG, _ORIGINAL)
    first = _empty_v4_checkpoint()
    parent = await saver.aput(graph_config, first, _METADATA, {})
    stage = with_final_checkpoint_writes(parent)
    seal = CheckpointSeal(turn=1, final=True, verdicts=())
    value = seal.model_dump(mode="json")
    last = _empty_v4_checkpoint()
    last["channel_values"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = value
    last["channel_versions"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = "1"
    versions: ChannelVersions = {MEIVA_HARNESS_CHECKPOINT_CHANNEL: "1"}
    with pytest.raises(ValueError, match="no staged final writes"):
        _ = await saver.aput(stage, last, _METADATA, versions)
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        assert object_of(conn.execute("SELECT count() FROM receipt_evidence").fetchone) == (0,)


async def test_stall_settlement_accepts_no_staged_writes(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database, settle=_record_receipt)
    graph_config = bind_checkpoint_incarnation(_CONFIG, _ORIGINAL)
    first = _empty_v4_checkpoint()
    parent = await saver.aput(graph_config, first, _METADATA, {})
    stage = meiva_harness_checkpoint_config(parent, stall_settlement=True)
    seal = CheckpointSeal(turn=1, final=True, verdicts=())
    value = seal.model_dump(mode="json")
    last = _empty_v4_checkpoint()
    last["channel_values"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = value
    last["channel_versions"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = "1"
    versions: ChannelVersions = {MEIVA_HARNESS_CHECKPOINT_CHANNEL: "1"}
    _ = await saver.aput(stage, last, _METADATA, versions)
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        assert object_of(conn.execute("SELECT count() FROM receipt_evidence").fetchone) == (1,)


async def test_rejected_parent_checkpoint_writer(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database)
    first = _empty_v4_checkpoint()
    bad: RunnableConfig = {"configurable": {"thread_id": _THREAD, "checkpoint_id": "000"}}
    with pytest.raises(InvalidMeivaHarnessCheckpointError, match="missing checkpoint"):
        _ = await saver.aput(bad, first, _METADATA, {})
    parent = await saver.aput(_CONFIG, first, _METADATA, {})
    _ = await saver.aput_writes(parent, [("some", "write")], "after-parent")
    latest = await saver.aget_tuple(_CONFIG)
    assert latest is not None and latest.checkpoint["id"] == first["id"]


async def test_checkpoint_seal_requires_a_process_identity(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database)

    def checkpoint() -> Checkpoint:
        seal = CheckpointSeal(turn=1, final=False, verdicts=())
        checkpoint = _empty_v4_checkpoint()
        checkpoint["channel_values"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = seal.model_dump(
            mode="json"
        )
        return checkpoint

    versions: ChannelVersions = {MEIVA_HARNESS_CHECKPOINT_CHANNEL: "1"}
    with pytest.raises(ValueError, match="no process identity"):
        _ = await saver.aput(_CONFIG, checkpoint(), _METADATA, versions)


async def test_checkpoint_seal_rejects_a_stop_for_another_turn(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database)
    bound = bind_checkpoint_incarnation(_CONFIG, _ORIGINAL)
    request = StopRequest(
        command_id=1,
        kind="interrupt",
        turn=2,
        reason=InterruptReason.USER,
        source="user",
        deadline=datetime(2026, 1, 1, tzinfo=UTC),
    )
    receipt = StopReceipt(request=request, state="stopped")
    versions: ChannelVersions = {MEIVA_HARNESS_CHECKPOINT_CHANNEL: "1"}

    def checkpoint(seal: CheckpointSeal) -> Checkpoint:
        value = _empty_v4_checkpoint()
        value["channel_values"][MEIVA_HARNESS_CHECKPOINT_CHANNEL] = seal.model_dump(mode="json")
        return value

    with pytest.raises(ValueError, match="another turn"):
        _ = await saver.aput(
            bound,
            checkpoint(CheckpointSeal(turn=1, final=False, verdicts=(), stop_receipts=(receipt,))),
            _METADATA,
            versions,
        )
    with pytest.raises(ValueError, match="another turn"):
        _ = await saver.aput(
            bound,
            checkpoint(CheckpointSeal(turn=1, final=False, verdicts=(), first_stop=request)),
            _METADATA,
            versions,
        )


async def test_early_start_writes_commit_with_their_input_checkpoint(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    _setup(database)
    saver = _saver(database)
    source = with_final_checkpoint_writes(bind_checkpoint_incarnation(_CONFIG, _ORIGINAL))
    first = _empty_v4_checkpoint()
    target: RunnableConfig = {
        **source,
        "configurable": {**source.get("configurable", {}), "checkpoint_id": first["id"]},
    }
    writes = [("branch:to:claim", None)]
    with pytest.raises(InvalidMeivaHarnessCheckpointError, match="missing checkpoint"):
        await saver.aput_writes(target, writes, "ordinary-step")
    await saver.aput_writes(target, writes, "start", f"~__pregel_pull, {START}")
    with MEIVA_HARNESS_DB.read(database, timeout_s=1) as conn:
        assert conn.execute("SELECT count() FROM meiva_harness_checkpoint_writes").fetchone() == (
            0,
        )
    with pytest.raises(ValueError, match="require their input checkpoint"):
        _ = await saver.aput(source, first, _METADATA, {})
    committed = await saver.aput(source, first, {**_METADATA, "source": "input"}, {})
    cold = _saver(database)
    saved = await cold.aget_tuple(committed)
    assert saved is not None
    assert saved.pending_writes == [("start", "branch:to:claim", None)]


def test_get_next_version_uses_injected_rng(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    first = _saver(database, rng=random.Random(42))  # noqa: S311 — deterministic test seed
    second = _saver(database, rng=random.Random(42))  # noqa: S311 — deterministic test seed
    other = _saver(database, rng=random.Random(43))  # noqa: S311 — deterministic test seed
    v1 = first.get_next_version(None, None)
    v2 = second.get_next_version(None, None)
    v3 = other.get_next_version(None, None)
    assert v1 == v2
    assert v1 != v3
    assert v1.startswith(f"{1:032}.")
    assert first.get_next_version(v1, None).startswith(f"{2:032}.")
