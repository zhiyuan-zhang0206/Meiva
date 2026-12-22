"""The memory-search server boots from its explicit config value."""

from __future__ import annotations

import asyncio
import random
import time
from pathlib import Path

import httpx
import pytest

from base.api_contracts.harness.model.embedding_space import get_descriptor
from base.host.env.tests import port_lease
from meiva_meta_harness.derived.memory_search import daemon
from meiva_meta_harness.derived.memory_search.config import MemorySearchConfig


# meiva:note
# One port this session holds, from the host-wide lease: the number is refused to
# every other live holder on the host, so two workers — or two runs of one shard on
# one machine — cannot be given it.
def _free_port() -> int:
    return port_lease.lease_ports(1, rng=random.SystemRandom())[0]


async def test_storage_boot_serves_the_provider_width_over_a_real_socket(tmp_path: Path) -> None:
    descriptor = get_descriptor("gemini")
    config = MemorySearchConfig(
        home=tmp_path,
        memory_search_pidfile=tmp_path / "memory-search.pid",
        memory_search_data_dir=tmp_path,
        memory_search_port=_free_port(),
        memory_search_max_batch_rows=10,
    )
    server = await daemon.build_server(config)
    serving = asyncio.create_task(server.serve())
    try:
        deadline = time.monotonic() + 10.0
        while not server.started:
            assert not serving.done(), "the server stopped before it started"
            assert time.monotonic() < deadline, "the server did not start"
            await asyncio.sleep(0.02)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{config.memory_search_port}",
            headers={"x-meiva-embedding-space": descriptor.fingerprint},
        ) as client:
            schemas = (await client.get("/openapi.json")).json()["components"]["schemas"]
            meta = (await client.get("/v1/meta")).json()
            too_wide = await client.post(
                "/v1/search", json={"vector": [0.0] * (descriptor.dim + 1), "k": 1}
            )
            unconfigured_text = await client.post("/v1/search_text", json={"query": "hi", "k": 1})
    finally:
        server.should_exit = True
        await serving
    assert schemas["SearchBody"]["properties"]["vector"]["maxItems"] == descriptor.dim
    assert meta == {}
    assert too_wide.status_code == 422
    assert unconfigured_text.status_code == 503


def test_listener_bind_hosts_adds_loopback_for_non_loopback_only() -> None:
    assert daemon.listener_bind_hosts("127.0.0.1") == ("127.0.0.1",)
    assert daemon.listener_bind_hosts("::1") == ("::1",)
    assert daemon.listener_bind_hosts("::ffff:127.0.0.1") == ("::ffff:127.0.0.1",)
    assert daemon.listener_bind_hosts("10.20.30.40") == ("10.20.30.40", "127.0.0.1")
    assert daemon.listener_bind_hosts("fd00::1") == ("fd00::1", "127.0.0.1")


def test_bind_listener_sockets_handles_single_and_dual_bind_and_cleans_up() -> None:
    single = daemon.bind_listener_sockets(daemon.listener_bind_hosts("127.0.0.1"), 0)
    try:
        assert len(single) == 1
        assert single[0].getsockname()[0] == "127.0.0.1"
    finally:
        for sock in single:
            sock.close()

    dual = daemon.bind_listener_sockets(("::1", "127.0.0.1"), 0)
    try:
        assert len(dual) == 2
        assert dual[0].getsockname()[1] == dual[1].getsockname()[1]
        assert {sock.getsockname()[0] for sock in dual} == {"::1", "127.0.0.1"}
    finally:
        for sock in dual:
            sock.close()

    with pytest.raises(OSError):
        _ = daemon.bind_listener_sockets(("127.0.0.1", "192.0.2.1"), 0)


async def test_run_serves_over_explicit_socket_bind(tmp_path: Path) -> None:
    config = MemorySearchConfig(
        home=tmp_path,
        memory_search_pidfile=tmp_path / "memory-search.pid",
        memory_search_data_dir=tmp_path,
        memory_search_port=_free_port(),
        memory_search_max_batch_rows=10,
    )
    assert config.embedding_timeout_s == 8.0
    server = await daemon.build_server(config)
    sockets = daemon.bind_listener_sockets(
        daemon.listener_bind_hosts(config.bind_host), config.memory_search_port
    )
    serving = asyncio.create_task(server.serve(sockets=sockets))
    try:
        deadline = time.monotonic() + 10.0
        while not server.started:
            assert not serving.done(), "the server stopped before it started"
            assert time.monotonic() < deadline, "the server did not start"
            await asyncio.sleep(0.02)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{config.memory_search_port}"
        ) as client:
            resp = await client.get("/healthz")
            assert resp.status_code == 200
            assert resp.json() == {"status": "ok"}
    finally:
        server.should_exit = True
        await serving
        for sock in sockets:
            sock.close()


def test_build_query_embedder_uses_gemini_api_key_from_credentials_file(tmp_path: Path) -> None:
    from base.embeddings.gemini import GeminiQueryEmbedder

    creds = tmp_path / "credentials"
    _ = creds.write_text("GEMINI_API_KEY=fixture-gemini\n", encoding="utf-8")
    creds.chmod(0o600)
    config = MemorySearchConfig(
        home=tmp_path,
        memory_search_pidfile=tmp_path / "memory-search.pid",
        memory_search_data_dir=tmp_path,
        memory_search_port=_free_port(),
        memory_search_max_batch_rows=10,
        credentials_file=creds.resolve(),
        require_api_key=True,
    )
    import os

    embedder = daemon.build_query_embedder(config, uid=os.geteuid())
    assert isinstance(embedder, GeminiQueryEmbedder)
    assert embedder.fingerprint == get_descriptor("gemini").fingerprint

    empty_creds = tmp_path / "empty-credentials"
    _ = empty_creds.write_text("OPENAI_API_KEY=other\n", encoding="utf-8")
    empty_creds.chmod(0o600)
    missing = MemorySearchConfig(
        home=tmp_path,
        memory_search_pidfile=tmp_path / "memory-search.pid",
        memory_search_data_dir=tmp_path,
        memory_search_port=_free_port(),
        memory_search_max_batch_rows=10,
        credentials_file=empty_creds.resolve(),
        require_api_key=True,
    )
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        _ = daemon.build_query_embedder(missing, uid=os.geteuid())


def test_build_decision_reranker_uses_gemini_api_key_from_credentials_file(tmp_path: Path) -> None:
    import os

    from meiva_meta_harness.derived.memory_search.decision_client import GeminiDecisionReranker

    creds = tmp_path / "credentials"
    _ = creds.write_text("GEMINI_API_KEY=fixture-gemini\n", encoding="utf-8")
    creds.chmod(0o600)
    config = MemorySearchConfig(
        home=tmp_path,
        memory_search_pidfile=tmp_path / "memory-search.pid",
        memory_search_data_dir=tmp_path,
        memory_search_port=_free_port(),
        memory_search_max_batch_rows=10,
        credentials_file=creds.resolve(),
        require_api_key=True,
    )
    reranker = daemon.build_decision_reranker(config, uid=os.geteuid())
    assert isinstance(reranker, GeminiDecisionReranker)

    no_creds = MemorySearchConfig(
        home=tmp_path,
        memory_search_pidfile=tmp_path / "memory-search.pid",
        memory_search_data_dir=tmp_path,
        memory_search_port=_free_port(),
        memory_search_max_batch_rows=10,
    )
    assert daemon.build_decision_reranker(no_creds, uid=os.geteuid()) is None


def test_schema_vector_bound_belongs_to_each_app(tmp_path: Path) -> None:
    from meiva_meta_harness.derived.memory_search.app import build_app
    from meiva_meta_harness.derived.memory_search.store import MemoryStore

    for dim in (3, 7):
        app = build_app(
            MemoryStore(tmp_path / f"vectors-{dim}.npz", dim=dim, fingerprint=f"test:{dim}"),
            10,
            embedding_dim=dim,
        )
        schemas = app.openapi()["components"]["schemas"]
        for name in ("UpsertBody", "SearchBody"):
            assert schemas[name]["properties"]["vector"]["maxItems"] == dim
