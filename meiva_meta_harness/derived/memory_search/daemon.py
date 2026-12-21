from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import sys
from collections.abc import Sequence
from ipaddress import ip_address

import uvicorn
from pydantic import TypeAdapter

from base.api_contracts.harness.model.embedding_space import GEMINI_DESCRIPTOR
from base.daemon.pidfile import acquire_pidfile, pidfile_holds_daemon, remove_pidfile
from base.daemon.shutdown import cancel_and_drain, install_graceful_shutdown
from base.host.boundary.untyped import object_of
from base.host.exit_codes import hard_exit as _hard_exit
from base.host.net.auth import read_token_file
from base.log.process import start_process_logging
from base.paths import meiva_home
from meiva.support.credentials import read_credentials_file
from meiva_meta_harness.derived.memory_search.app import DecisionReranker, QueryEmbedder, build_app
from meiva_meta_harness.derived.memory_search.cli import parse_explicit_config
from meiva_meta_harness.derived.memory_search.config import MemorySearchConfig
from meiva_meta_harness.derived.memory_search.store import MemoryStore

_log = logging.getLogger("meiva_meta_harness.derived.memory_search.daemon")
_API_KEY_ENV = "GEMINI_API_KEY"


def _is_running(config: MemorySearchConfig) -> bool:
    return pidfile_holds_daemon(
        config.memory_search_pidfile, "meiva_meta_harness.derived.memory_search.daemon"
    )


def listener_bind_hosts(bind_host: str) -> tuple[str, ...]:
    """Return the IP literals to bind; non-loopback listeners also bind `127.0.0.1`."""
    address = ip_address(bind_host)
    effective = (
        address.ipv4_mapped if address.version == 6 and address.ipv4_mapped is not None else address
    )
    if effective.is_loopback:
        return (bind_host,)
    return (bind_host, "127.0.0.1")


_SOCKNAME_ADAPTER: TypeAdapter[tuple[str, int] | tuple[str, int, int, int]] = TypeAdapter(
    tuple[str, int] | tuple[str, int, int, int]
)


def _bound_port(sock: socket.socket) -> int:
    return _SOCKNAME_ADAPTER.validate_python(object_of(sock.getsockname))[1]


def bind_listener_sockets(hosts: Sequence[str], port: int) -> list[socket.socket]:
    sockets: list[socket.socket] = []
    target_port = port
    try:
        for host in hosts:
            address = ip_address(host)
            family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
            sock = socket.socket(family=family, type=socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6 and hasattr(socket, "IPV6_V6ONLY"):
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                sock.bind((host, target_port))
                sock.settimeout(0.0)
            except Exception:
                sock.close()
                raise
            sockets.append(sock)
            if target_port == 0:
                target_port = _bound_port(sock)
    except Exception:
        for sock in sockets:
            sock.close()
        raise
    return sockets


def _read_gemini_api_key(config: MemorySearchConfig, *, uid: int) -> str | None:
    api_key: str | None = None
    if config.credentials_file is not None:
        raw = read_credentials_file(config.credentials_file, uid=uid).get(_API_KEY_ENV)
        api_key = raw.strip() if raw and raw.strip() else None
    if config.require_api_key and not api_key:
        raise RuntimeError(
            f"memory-search requires an API key but no {_API_KEY_ENV} was read from "
            "--credentials-file"
        )
    return api_key


def build_query_embedder(config: MemorySearchConfig, *, uid: int) -> QueryEmbedder | None:
    api_key = _read_gemini_api_key(config, uid=uid)
    if api_key is None:
        return None
    # Keep httpx out of memory_search.daemon's module-import graph.
    from base.embeddings.gemini import GeminiQueryEmbedder

    return GeminiQueryEmbedder(
        api_key=api_key,
        timeout_s=config.embedding_timeout_s,
    )


def build_decision_reranker(config: MemorySearchConfig, *, uid: int) -> DecisionReranker | None:
    api_key = _read_gemini_api_key(config, uid=uid)
    if api_key is None:
        return None
    # Keep httpx out of memory_search.daemon's module-import graph.
    from meiva_meta_harness.derived.memory_search.decision_client import GeminiDecisionReranker

    return GeminiDecisionReranker(
        api_key=api_key,
        timeout_s=config.embedding_timeout_s,
    )


# meiva:note
# Load the store and return the server that will serve it.
async def build_server(config: MemorySearchConfig) -> uvicorn.Server:
    descriptor = GEMINI_DESCRIPTOR
    cluster_token: str | None = None
    if config.require_auth:
        if config.token_file is None:
            raise ValueError("require_auth requires token_file")
        cluster_token = read_token_file(config.token_file, uid=os.geteuid())
    uid = os.geteuid()
    query_embedder = build_query_embedder(config, uid=uid)
    decision_reranker = build_decision_reranker(config, uid=uid)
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
                decision_reranker=decision_reranker,
            ),
            host=config.bind_host,
            port=config.memory_search_port,
            log_level="warning",
            access_log=False,
            log_config=None,
        )
    )


# meiva:note
# Serve until the graceful-shutdown signal fires. Non-loopback listeners also bind
# 127.0.0.1 on the same port so the local memory-indexer satisfies loopback-only writes.
async def run(config: MemorySearchConfig) -> None:
    server = await build_server(config)
    sockets = bind_listener_sockets(
        listener_bind_hosts(config.bind_host), config.memory_search_port
    )
    try:
        await server.serve(sockets=sockets)
    finally:
        for sock in sockets:
            sock.close()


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
