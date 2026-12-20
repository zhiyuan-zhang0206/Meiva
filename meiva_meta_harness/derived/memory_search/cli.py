# meiva:note
# Explicit CLI launch of the memory-search daemon: every value comes from flags and defaults
# derived from `--meiva-home`, so a managed host sidecar starts it with no configuration owner, no
# remote configuration fetch and no database.

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path

from base.host.env.port_table import FIXED_PORTS
from meiva_meta_harness.derived.memory_search.config import MemorySearchConfig

DEFAULT_PORT = FIXED_PORTS["memory_search"]
DEFAULT_MAX_BATCH_ROWS = 65536
DEFAULT_EMBEDDING_BACKEND = "gemini"


class _Args(argparse.Namespace):
    home: Path
    data_dir: Path | None
    pidfile: Path | None
    port: int
    max_batch_rows: int
    embedding_backend: str
    embedding_revision: str | None


def parse_explicit_config(argv: Sequence[str], *, default_home: Path) -> MemorySearchConfig:
    parser = argparse.ArgumentParser(description="Memory search service (explicit launch)")
    _ = parser.add_argument("--meiva-home", dest="home", type=Path, default=default_home)
    _ = parser.add_argument("--data-dir", type=Path, default=None)
    _ = parser.add_argument("--pidfile", type=Path, default=None)
    _ = parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    _ = parser.add_argument("--max-batch-rows", type=int, default=DEFAULT_MAX_BATCH_ROWS)
    _ = parser.add_argument("--embedding-backend", default=DEFAULT_EMBEDDING_BACKEND)
    _ = parser.add_argument("--embedding-revision", default=None)
    ns = parser.parse_args(argv, namespace=_Args())
    home = ns.home.resolve()
    data_dir, pidfile, port, max_rows = ns.data_dir, ns.pidfile, ns.port, ns.max_batch_rows
    if not 0 < port < 65536:
        parser.error("--port must be in 1..65535")
    if max_rows < 1:
        parser.error("--max-batch-rows must be positive")
    return MemorySearchConfig(
        home=home,
        memory_search_pidfile=(pidfile or home / "run" / "memory_search.pid"),
        memory_search_data_dir=(data_dir or home / "memory-search"),
        memory_search_port=port,
        memory_search_max_batch_rows=max_rows,
        embedding_name=ns.embedding_backend,
        embedding_revision=ns.embedding_revision,
    )
