from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

import numpy as np

from base.api_contracts.memory_search import KIND_BODY, ChunkHit
from meiva_meta_harness.derived.memory_search.store import MemoryStore


class StoreBackend:
    name = "store"

    def __init__(self, data_file: Path, *, dim: int, fingerprint: str) -> None:
        self._data_file = data_file
        self._dim = dim
        self.store = MemoryStore(data_file, dim=dim, fingerprint=fingerprint)

    def reopen(self, fingerprint: str) -> StoreBackend:
        reopened = StoreBackend(self._data_file, dim=self._dim, fingerprint=fingerprint)
        reopened.store.load()
        return reopened

    def rows(self, path: Path | str) -> set[tuple[str, int]]:
        target = path if isinstance(path, str) else path.name
        return {
            (row.kind, row.chunk_idx) for row in self.store._snapshot.rows if row.path == target
        }

    def connect(self) -> None:
        pass

    def close(self) -> None:
        pass

    def upsert(
        self,
        path: str,
        mtime: float,
        content_hash: str,
        embedding: np.ndarray,
        *,
        kind: str = KIND_BODY,
        chunk_idx: int = 0,
    ) -> None:
        self.store.upsert(path, mtime, content_hash, embedding, kind=kind, chunk_idx=chunk_idx)

    def upsert_many(self, rows: Sequence[tuple[str, float, str, np.ndarray, str, int]]) -> None:
        self.store.upsert_many(rows)

    def delete(self, path: str) -> None:
        self.store.delete(path)

    def delete_stale_rows(self, entries: Sequence[tuple[str, dict[str, int]]]) -> None:
        self.store.delete_stale_rows(entries)

    def all_meta(self) -> dict[str, tuple[float, str, str]]:
        return self.store.all_meta()

    def search_topk(
        self, query_vector: np.ndarray, k: int, *, chunks_per_path: int = 1
    ) -> list[ChunkHit]:
        return self.store.search_topk(query_vector, k, chunks_per_path=chunks_per_path)

    async def search_topk_async(
        self, query_vector: np.ndarray, k: int, *, timeout: float, chunks_per_path: int = 1
    ) -> list[ChunkHit]:
        return self.store.search_topk(query_vector, k, chunks_per_path=chunks_per_path)
