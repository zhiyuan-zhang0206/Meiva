# meiva:note
# Explicit CLI launch of the memory-search daemon: every value comes from flags and defaults
# derived from `--meiva-home`, so a managed host sidecar starts it with no configuration owner, no
# remote configuration fetch and no database.

from __future__ import annotations

import argparse
from collections.abc import Sequence
from ipaddress import ip_network
from pathlib import Path

from base.host.env.port_table import FIXED_PORTS
from meiva_meta_harness.derived.memory_search.config import MemorySearchConfig

DEFAULT_PORT = FIXED_PORTS["memory_search"]
DEFAULT_MAX_BATCH_ROWS = 65536
DEFAULT_EMBEDDING_BACKEND = "embeddinggemma"
DEFAULT_BIND_HOST = "127.0.0.1"
DEFAULT_EMBEDDING_TIMEOUT_S = 3.0


class _Args(argparse.Namespace):
    home: Path
    data_dir: Path | None
    pidfile: Path | None
    port: int
    bind_host: str
    max_batch_rows: int
    embedding_backend: str
    embedding_revision: str | None
    embedding_endpoint: str | None
    embedding_model: str | None
    embedding_timeout: float
    credentials_file: Path | None
    require_api_key: bool
    require_cluster_token: bool
    cluster_token_file: Path | None
    protected_peer_network: str | None


def parse_explicit_config(argv: Sequence[str], *, default_home: Path) -> MemorySearchConfig:
    parser = argparse.ArgumentParser(description="Memory search service (explicit launch)")
    _ = parser.add_argument("--meiva-home", dest="home", type=Path, default=default_home)
    _ = parser.add_argument("--data-dir", type=Path, default=None)
    _ = parser.add_argument("--pidfile", type=Path, default=None)
    _ = parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    _ = parser.add_argument("--bind-host", default=DEFAULT_BIND_HOST)
    _ = parser.add_argument("--max-batch-rows", type=int, default=DEFAULT_MAX_BATCH_ROWS)
    _ = parser.add_argument("--embedding-backend", default=DEFAULT_EMBEDDING_BACKEND)
    _ = parser.add_argument("--embedding-revision", default=None)
    _ = parser.add_argument("--embedding-endpoint", default=None)
    _ = parser.add_argument("--embedding-model", default=None)
    _ = parser.add_argument("--embedding-timeout", type=float, default=DEFAULT_EMBEDDING_TIMEOUT_S)
    _ = parser.add_argument("--credentials-file", type=Path, default=None)
    _ = parser.add_argument("--require-api-key", action="store_true")
    _ = parser.add_argument("--require-cluster-token", action="store_true")
    _ = parser.add_argument("--cluster-token-file", type=Path, default=None)
    _ = parser.add_argument("--protected-peer-network", default=None)
    ns = parser.parse_args(argv, namespace=_Args())
    home = ns.home.resolve()
    data_dir, pidfile, port, max_rows = ns.data_dir, ns.pidfile, ns.port, ns.max_batch_rows
    if not 0 < port < 65536:
        parser.error("--port must be in 1..65535")
    if max_rows < 1:
        parser.error("--max-batch-rows must be positive")
    protected_net = None
    if ns.protected_peer_network is not None:
        try:
            protected_net = ip_network(ns.protected_peer_network, strict=False)
        except ValueError as exc:
            parser.error(f"--protected-peer-network invalid: {exc}")
    cluster_token_file = None if ns.cluster_token_file is None else ns.cluster_token_file.resolve()
    credentials_file = None if ns.credentials_file is None else ns.credentials_file.resolve()
    try:
        return MemorySearchConfig(
            home=home,
            memory_search_pidfile=(pidfile or home / "run" / "memory_search.pid"),
            memory_search_data_dir=(data_dir or home / "memory-search"),
            memory_search_port=port,
            memory_search_max_batch_rows=max_rows,
            embedding_name=ns.embedding_backend,
            embedding_revision=ns.embedding_revision,
            bind_host=ns.bind_host,
            require_cluster_token=ns.require_cluster_token,
            cluster_token_file=cluster_token_file,
            protected_peer_network=protected_net,
            embedding_endpoint=ns.embedding_endpoint,
            embedding_model=ns.embedding_model,
            credentials_file=credentials_file,
            require_api_key=ns.require_api_key,
            embedding_timeout_s=ns.embedding_timeout,
        )
    except ValueError as exc:
        parser.error(str(exc))
