from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class MemorySearchConfig:
    home: Path
    memory_search_pidfile: Path
    memory_search_data_dir: Path
    memory_search_port: int
    memory_search_max_batch_rows: int
    embedding_name: str
    embedding_revision: str | None = None
