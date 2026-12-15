# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

import asyncio
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass
from sqlite3 import Connection

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    DeltaChannelHistory,
)
from langgraph.checkpoint.postgres.base import BasePostgresSaver
from langgraph.constants import START

from agent.runtime.native.seal import (
    FinalWrites,
    final_checkpoint_writes,
    native_checkpoint_metadata,
    native_checkpoint_needs_settlement,
    native_checkpoint_seal,
)
from agent.runtime.native.sqlite_checkpoint import SQLiteCheckpointStore, checkpoint_coordinates
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.delta_read_compat import (
    bind_checkpoint_incarnation,
    checkpoint_incarnation,
)
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    CheckpointSeal,
    RuntimeIncarnation,
    StaleIncarnationError,
)


@dataclass(frozen=True, slots=True)
class SQLiteCheckpointAccess:
    thread_id: str
    read: Callable[[], AbstractContextManager[Connection]]
    write: Callable[[], AbstractContextManager[Connection]]
    require_original_writer: Callable[[Connection], None]
    settle: Callable[[Connection, str, CheckpointSeal], None] | None = None
    original_incarnation: RuntimeIncarnation | None = None


class SQLiteNativeSaver(BasePostgresSaver):
    def __init__(
        self, access: SQLiteCheckpointAccess, *, serde: CheckpointSerializer | None = None
    ) -> None:
        self._codec = serde or CheckpointSerializer(
            allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES
        )
        super().__init__(serde=self._codec)
        self._access = access
        self._write_order = asyncio.Lock()
        self._input_writes: dict[tuple[str, str], list[FinalWrites]] = {}

    def _check_scope(self, config: RunnableConfig) -> tuple[str, str | None]:
        thread, namespace, checkpoint_id = checkpoint_coordinates(config)
        if thread != self._access.thread_id:
            raise StaleIncarnationError("native checkpoint belongs to a different admitted thread")
        return namespace, checkpoint_id

    def _check_writer(self, config: RunnableConfig) -> None:
        if checkpoint_incarnation(config) != self._access.original_incarnation:
            raise StaleIncarnationError("native checkpoint writer differs from original admission")

    def get_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        _ = self._check_scope(config)
        with self._access.read() as conn:
            return SQLiteCheckpointStore(conn, self._codec).get_tuple(config)

    async def aget_tuple(self, config: RunnableConfig) -> CheckpointTuple | None:
        return await asyncio.to_thread(self.get_tuple, config)

    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        _ = self._check_scope(config)
        with self._access.read() as conn:
            return SQLiteCheckpointStore(conn, self._codec).get_delta_channel_history(
                config=config, channels=channels
            )

    async def aget_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]:
        return await asyncio.to_thread(
            self.get_delta_channel_history, config=config, channels=channels
        )

    async def aput(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        namespace, _ = self._check_scope(config)
        key = (namespace, checkpoint["id"])
        async with self._write_order:
            waiting = self._input_writes.get(key, [])
            if waiting and metadata.get("source") != "input":
                raise ValueError("Native start writes require their input checkpoint")
            if self._input_writes and key not in self._input_writes:
                raise ValueError("Native input checkpoint did not precede the next step")
            saved = await asyncio.to_thread(
                self._put, config, checkpoint, metadata, new_versions, waiting
            )
            _ = self._input_writes.pop(key, None)
            return saved

    def _put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
        input_writes: Sequence[FinalWrites],
    ) -> RunnableConfig:
        namespace, parent = self._check_scope(config)
        self._check_writer(config)
        incumbent = checkpoint_incarnation(config)
        seal = native_checkpoint_seal(checkpoint, new_versions, incumbent)
        if (
            NATIVE_CHECKPOINT_CHANNEL in new_versions
            and checkpoint["channel_values"].get(NATIVE_CHECKPOINT_CHANNEL) is not None
            and seal is None
        ):
            raise StaleIncarnationError("native checkpoint evidence has no original admission")
        if seal is not None:
            if namespace:
                raise ValueError("native checkpoint seals require the root namespace")
            metadata = native_checkpoint_metadata(metadata, seal.model_dump(mode="json"))
        with self._access.write() as conn:
            self._access.require_original_writer(conn)
            store = SQLiteCheckpointStore(conn, self._codec)
            saved, replay = store.write_checkpoint(config, checkpoint, metadata, new_versions)
            for batch in input_writes:
                store.put_writes(saved, batch.writes, batch.task_id, batch.task_path)
            if not replay and seal is not None and native_checkpoint_needs_settlement(seal):
                self._settle(conn, store, config, parent, checkpoint["id"], seal)
        return bind_checkpoint_incarnation(saved, incumbent)

    def _settle(
        self,
        conn: Connection,
        store: SQLiteCheckpointStore,
        config: RunnableConfig,
        parent: str | None,
        checkpoint_id: str,
        seal: CheckpointSeal,
    ) -> None:
        staged = final_checkpoint_writes(config)
        step = staged.by_parent.get(parent) if staged is not None and parent is not None else None
        if not step or self._access.settle is None:
            raise RuntimeError("native settlement checkpoint requires staged writes and settlement")
        for batch in step:
            store.put_writes(config, batch.writes, batch.task_id, batch.task_path)
        self._access.settle(conn, checkpoint_id, seal)

    async def aput_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, object]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        namespace, parent = self._check_scope(config)
        self._check_writer(config)
        staged = final_checkpoint_writes(config)
        if (
            staged is not None
            and parent is not None
            and staged.stage(parent, writes, task_id, task_path)
        ):
            return
        # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
        async with self._write_order:
            batch = FinalWrites(writes, task_id, task_path)
            pending = (
                (namespace, parent)
                if staged is not None
                and parent is not None
                and task_path == f"~__pregel_pull, {START}"
                else None
            )
            if await asyncio.to_thread(self._put_writes, config, batch, pending):
                return
            if pending is None or (self._input_writes and pending not in self._input_writes):
                raise ValueError("Native start writes differ from the pending input checkpoint")
            self._input_writes.setdefault(pending, []).append(batch)

    def _put_writes(
        self,
        config: RunnableConfig,
        batch: FinalWrites,
        pending: tuple[str, str] | None,
    ) -> bool:
        with self._access.write() as conn:
            self._access.require_original_writer(conn)
            store = SQLiteCheckpointStore(conn, self._codec)
            if pending is not None and not store.has_checkpoint((self._access.thread_id, *pending)):
                return False
            store.put_writes(config, batch.writes, batch.task_id, batch.task_path)
            return True
