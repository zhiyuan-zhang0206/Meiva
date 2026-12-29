"""The memory-indexer write port and its row vocabulary."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

import numpy as np

from base.api_contracts.host.capabilities.memory_search import memory_content_hash as content_hash

__all__ = ["BATCH_COMMIT_TIMEOUT_S", "MemorySearchBackend", "content_hash"]

BATCH_COMMIT_TIMEOUT_S = 300.0
"""Bound of every mutation: each one rewrites the whole archive before it is acknowledged."""


class MemorySearchBackend(Protocol):
    """The metadata and batch writes used by index processing."""

    def all_meta(self) -> dict[str, tuple[float, str, str]]: ...

    def delete(self, path: str) -> None: ...

    def delete_stale_rows(self, entries: Sequence[tuple[str, dict[str, int]]]) -> None: ...

    def upsert_many(self, rows: Sequence[tuple[str, float, str, np.ndarray, str, int]]) -> None: ...
