# meiva:link mmhr/docs/services/gateway_side/memory_indexer/memory_indexer.md

from __future__ import annotations

import math
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import NamedTuple

import numpy as np
from numpy.typing import NDArray

from base.api_contracts.host.capabilities.memory_search import EXCLUDED_MEMORY_BASENAMES, ChunkHit
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of


def array_items(array: NDArray[np.generic]) -> list[object]:
    items = object_of(array.tolist)
    if not is_object_list(items):
        raise ValueError("a 1-D array lists its items")
    return items


def array_number(value: object) -> float:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return float(value)
    raise ValueError("an array item is not a number")


class Row(NamedTuple):
    pk: str
    path: str
    kind: str
    chunk_idx: int
    mtime: float
    content_hash: str


@dataclass(frozen=True, slots=True)
class Snapshot:
    rows: tuple[Row, ...]
    matrix: np.ndarray[tuple[int, int], np.dtype[np.float32]]
    fingerprint: str
    norms: NDArray[np.float32]
    last_save_seconds: float | None = None
    saves: int = 0

    @classmethod
    def build(
        cls,
        rows: tuple[Row, ...],
        matrix: np.ndarray[tuple[int, int], np.dtype[np.float32]],
        fingerprint: str,
        *,
        saves: int = 0,
    ) -> Snapshot:
        norms = np.linalg.norm(matrix, axis=1)
        matrix.flags.writeable = False
        norms.flags.writeable = False
        return cls(rows, matrix, fingerprint, norms, saves=saves)

    def all_meta(self) -> dict[str, tuple[float, str, str]]:
        meta: dict[str, tuple[float, str, str]] = {}
        for row in self.rows:
            prev = meta.get(row.path)
            if prev is None or row.mtime > prev[0]:
                meta[row.path] = (row.mtime, row.content_hash, self.fingerprint)
        return meta

    def search_topk(
        self,
        query_vector: np.ndarray,
        k: int,
        *,
        chunks_per_path: int = 1,
        exclude: Collection[str] = (),
        excluded_basenames: Collection[str] = EXCLUDED_MEMORY_BASENAMES,
    ) -> list[ChunkHit]:
        if chunks_per_path < 1:
            raise ValueError(f"chunks_per_path must be >= 1, got {chunks_per_path}")
        query = query_vector.astype(np.float32).reshape(-1)
        dim = self.matrix.shape[1]
        if query.shape != (dim,):
            raise ValueError(f"query shape {query.shape} != ({dim},)")
        if not self.rows:
            return []
        excluded_paths = frozenset(exclude)
        excluded_names = frozenset(excluded_basenames)
        q_norm = float(np.linalg.norm(query))
        if not math.isfinite(q_norm):
            raise ValueError("query vector must have a finite norm")
        if q_norm == 0.0:
            return self._zero_query_hits(k, chunks_per_path, excluded_paths, excluded_names)
        scores = [array_number(c) for c in array_items(self.matrix @ query / (self.norms * q_norm))]
        return self._top_chunks_per_path(scores, k, chunks_per_path, excluded_paths, excluded_names)

    @staticmethod
    def _is_excluded(
        row: Row, excluded_paths: frozenset[str], excluded_names: frozenset[str]
    ) -> bool:
        return row.path in excluded_paths or PurePosixPath(row.path).name in excluded_names

    def _zero_query_hits(
        self,
        k: int,
        chunks_per_path: int,
        excluded_paths: frozenset[str],
        excluded_names: frozenset[str],
    ) -> list[ChunkHit]:
        per_path: dict[str, list[int]] = {}
        for index, row in enumerate(self.rows):
            if self._is_excluded(row, excluded_paths, excluded_names):
                continue
            bucket = per_path.setdefault(row.path, [])
            if len(bucket) < chunks_per_path:
                bucket.append(index)
        selected = [idx for bucket in list(per_path.values())[:k] for idx in bucket]
        return [self._hit(index, 0.0) for index in selected]

    def _top_chunks_per_path(
        self,
        scores: list[float],
        k: int,
        chunks_per_path: int,
        excluded_paths: frozenset[str],
        excluded_names: frozenset[str],
    ) -> list[ChunkHit]:
        by_path: dict[str, list[int]] = {}
        for index, row in enumerate(self.rows):
            if self._is_excluded(row, excluded_paths, excluded_names):
                continue
            by_path.setdefault(row.path, []).append(index)
        per_path_best: list[list[int]] = []
        for indices in by_path.values():
            indices.sort(key=lambda idx: scores[idx], reverse=True)
            per_path_best.append(indices[:chunks_per_path])
        per_path_best.sort(key=lambda indices: scores[indices[0]], reverse=True)
        selected = [idx for indices in per_path_best[:k] for idx in indices]
        selected.sort(key=lambda idx: scores[idx], reverse=True)
        return [self._hit(index, scores[index]) for index in selected]

    def _hit(self, index: int, score: float) -> ChunkHit:
        row = self.rows[index]
        return ChunkHit(row.path, row.kind, row.chunk_idx, score, row.content_hash)
