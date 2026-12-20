"""The memory-indexer write port and its row vocabulary."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from typing import Protocol

import numpy as np

BATCH_COMMIT_TIMEOUT_S = 300.0


def content_hash(text: str) -> str:
    """sha256 hex digest of utf-8 bytes. Secondary gate when mtime is
    unreliable (e.g. touch without content change); avoids re-embedding
    unchanged content."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class MemorySearchBackend(Protocol):
    """The metadata and batch writes used by index processing."""

    def all_meta(self) -> dict[str, tuple[float, str, str]]: ...

    def delete(self, path: str) -> None: ...

    def delete_stale_rows(self, entries: Sequence[tuple[str, dict[str, int]]]) -> None: ...

    def upsert_many(self, rows: Sequence[tuple[str, float, str, np.ndarray, str, int]]) -> None: ...
