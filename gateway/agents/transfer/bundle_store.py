# meiva:note
# Request-scoped staging store for in-flight workspace transfer bundles on `app.state`.
#
# Lives on `FastAPI.state.agent_transfer_bundles` (no module-level mutable state). Each transfer
# stages its verified `MEIVA_WS_V1` bytes inside a `with store.stage(transfer_id, bundle_bytes):`
# block for the duration of the `workspace_transfer_import` RPC and removes them unconditionally on
# scope exit.
# meiva:link gateway/agents/docs/agent-transfer.md

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncGenerator, Generator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from uuid import UUID
from weakref import WeakValueDictionary

from ops.rpc_schemas.transfer import (
    HistoricalRecordSnapshot,
    HistoryFileKind,
    HistoryPartRequest,
)


@dataclass(frozen=True, slots=True)
class HistoricalSource:
    agent_id: int
    url: str
    records: tuple[HistoricalRecordSnapshot, ...]

    def part(self, binding: UUID, kind: HistoryFileKind, index: int) -> HistoryPartRequest | None:
        record = next(
            (record for record in self.records if record.source.binding_id == binding), None
        )
        file = record.files.get(kind) if record is not None else None
        if file is None or not 0 <= index < len(file.parts):
            return None
        return file.part(binding, kind, index)


class TransferBundleStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._bundles: dict[str, bytes] = {}
        self._history: dict[str, HistoricalSource] = {}
        self._operations: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def operation(self, principal: str, key: str) -> AsyncGenerator[None]:
        lock = self._operations.setdefault((principal, key), asyncio.Lock())
        async with lock:
            yield

    @contextmanager
    def stage(
        self, transfer_id: str, bundle_bytes: bytes, *, history: HistoricalSource | None = None
    ) -> Generator[None]:
        with self._lock:
            if transfer_id in self._bundles:
                raise RuntimeError(f"duplicate in-flight transfer_id: {transfer_id}")
            self._bundles[transfer_id] = bundle_bytes
            if history is not None:
                self._history[transfer_id] = history
        try:
            yield
        finally:
            with self._lock:
                _ = self._bundles.pop(transfer_id, None)
                _ = self._history.pop(transfer_id, None)

    def get(self, transfer_id: str) -> bytes | None:
        with self._lock:
            return self._bundles.get(transfer_id)

    def history(self, transfer_id: str) -> HistoricalSource | None:
        with self._lock:
            return self._history.get(transfer_id)
