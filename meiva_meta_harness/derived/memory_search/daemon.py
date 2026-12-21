from __future__ import annotations

import asyncio
import logging
import os
import re
import signal
import stat
import sys
from collections.abc import Sequence
from pathlib import Path

import uvicorn

from base.api_contracts.harness.model.embedding_space import get_descriptor
from base.daemon.pidfile import acquire_pidfile, pidfile_holds_daemon, remove_pidfile
from base.daemon.shutdown import cancel_and_drain, install_graceful_shutdown
from base.host.exit_codes import hard_exit as _hard_exit
from base.log.process import start_process_logging
from base.paths import meiva_home
from meiva.support.credentials import read_credentials_file
from meiva_meta_harness.derived.memory_search.app import QueryEmbedder, build_app
from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config
from meiva_meta_harness.derived.memory_search.config import MemorySearchConfig
from meiva_meta_harness.derived.memory_search.store import MemoryStore

_log = logging.getLogger("meiva_meta_harness.derived.memory_search.daemon")
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~-]{32,256}")
_API_KEY_ENV = "MEIVA_EMBEDDINGGEMMA_API_KEY"


def _is_running(config: MemorySearchConfig) -> bool:
    return pidfile_holds_daemon(
        config.memory_search_pidfile, "meiva_meta_harness.derived.memory_search.daemon"
    )


def _read_cluster_token_file(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise ValueError(f"cluster token file must be private to its owner: {path}")
        raw = handle.read(1025)
        if len(raw) > 1024:
            raise ValueError(f"cluster token file is too large: {path}")
    token = raw.decode("ascii").strip()
    if _TOKEN_RE.fullmatch(token) is None:
        raise ValueError("cluster token must be 32 to 256 URL-safe characters")
    return token


def _build_query_embedder(config: MemorySearchConfig, *, uid: int) -> QueryEmbedder | None:
    if config.embedding_endpoint is None or config.embedding_model is None:
        return None
    if config.embedding_revision is None:
        raise ValueError("embedding_revision is required when embedding_endpoint is set")
    api_key: str | None = None
    if config.credentials_file is not None:
        api_key = read_credentials_file(config.credentials_file, uid=uid).get(_API_KEY_ENV)
    if config.require_api_key and not api_key:
        raise RuntimeError(
            f"memory-search requires an API key but no {_API_KEY_ENV} was read from "
            "--credentials-file"
        )
    from base.embeddings.client import EmbeddingGemmaConfig, EmbeddingGemmaProvider

    return EmbeddingGemmaProvider(
        EmbeddingGemmaConfig(
            config.embedding_endpoint,
            config.embedding_model,
            config.embedding_revision,
            api_key,
        ),
        timeout_s=config.embedding_timeout_s,
    )


# meiva:note
# Load the store and return the server that will serve it.
async def build_server(config: MemorySearchConfig) -> uvicorn.Server:
    descriptor = get_descriptor(config.embedding_name, revision=config.embedding_revision)
    cluster_token: str | None = None
    if config.require_cluster_token:
        if config.cluster_token_file is None:
            raise ValueError("require_cluster_token requires cluster_token_file")
        cluster_token = _read_cluster_token_file(config.cluster_token_file)
    query_embedder = _build_query_embedder(config, uid=os.geteuid())
    store = MemoryStore(
        config.memory_search_data_dir / "vectors.npz",
        dim=descriptor.dim,
        fingerprint=descriptor.fingerprint,
    )
    await asyncio.to_thread(store.load)
    return uvicorn.Server(
        uvicorn.Config(
            build_app(
                store,
                config.memory_search_max_batch_rows,
                embedding_dim=descriptor.dim,
                cluster_token=cluster_token,
                query_embedder=query_embedder,
            ),
            host=config.bind_host,
            port=config.memory_search_port,
            log_level="warning",
            access_log=False,
            log_config=None,
        )
    )


# meiva:note
# Serve until the graceful-shutdown signal fires.
async def run(config: MemorySearchConfig) -> None:
    server = await build_server(config)
    await server.serve()


def _serve(config: MemorySearchConfig) -> int:
    """Serve until a stop signal, own the pidfile, return the exit code."""
    code = 0
    install_graceful_shutdown("memory_search")
    runner = asyncio.Runner()
    try:
        runner.run(run(config))
    except KeyboardInterrupt:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _log.info("[memory-search] interrupted, shutting down")
        failures = cancel_and_drain(runner)
        if failures:
            _log.error("[memory-search] async shutdown failed: %r", failures)
            code = 1
    except Exception:
        _log.exception("[memory-search] daemon crashed — uncaught exception escaped run()")
        code = 1
    finally:
        remove_pidfile(config.memory_search_pidfile)
    return code


def _claim_pidfile(config: MemorySearchConfig) -> None:
    if _is_running(config):
        sys.exit(1)
    config.memory_search_pidfile.parent.mkdir(parents=True, exist_ok=True)
    if not acquire_pidfile(
        config.memory_search_pidfile,
        "meiva_meta_harness.derived.memory_search.daemon",
        pid=os.getpid(),
    ):
        sys.exit(1)


def _main_explicit(config: MemorySearchConfig) -> None:
    """Explicit CLI launch: open the stderr and file log sinks, claim the pidfile, serve, exit."""
    _ = start_process_logging("memory_search", home=config.home)
    _claim_pidfile(config)
    _hard_exit(_serve(config))


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point: every value comes from flags (defaults derive from `MEIVA_HOME`)."""
    args = sys.argv[1:] if argv is None else list(argv)
    _main_explicit(parse_explicit_config(args, default_home=meiva_home()))


if __name__ == "__main__":
    from base.log import prepare_process_logging

    prepare_process_logging()
    main()
