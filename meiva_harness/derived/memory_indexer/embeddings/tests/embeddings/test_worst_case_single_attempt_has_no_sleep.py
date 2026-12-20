from __future__ import annotations

import asyncio
import threading
import time
from datetime import UTC, datetime
from typing import override

import httpx
import numpy as np
import pytest

from base.api_contracts.harness.model.embedding_space import get_descriptor
from base.embeddings.vectors import EmbeddingAPIError
from meiva_harness.derived.memory_indexer.embeddings import factory, gemini
from meiva_harness.derived.memory_indexer.embeddings.gemini import DIM, GeminiEmbeddingProvider
from meiva_harness.derived.memory_indexer.embeddings.tests.test_embeddings import (
    API_KEY,
    TIMEOUT_S,
    build_provider,
    embedding_server,
)
from meiva_harness.derived.memory_indexer.embeddings.tests.test_embeddings import (
    trickle_server as trickle_server,
)
from meiva_harness.lm.catalog import ModelCatalog


def _now() -> datetime:
    return datetime(2026, 8, 17, tzinfo=UTC)


def test_factory_builds_gemini(model_catalog: ModelCatalog) -> None:
    name = "gemini"
    assert isinstance(
        factory.get_provider(
            name,
            catalog=model_catalog,
            timeout_s=TIMEOUT_S,
            api_key=API_KEY,
            now=_now,
        ),
        GeminiEmbeddingProvider,
    )


def test_factory_unknown_backend_fails_fast(model_catalog: ModelCatalog) -> None:
    with pytest.raises(ValueError, match="unknown embedding provider"):
        factory.get_provider(
            "openai",
            catalog=model_catalog,
            timeout_s=TIMEOUT_S,
            api_key=API_KEY,
            now=_now,
        )


def test_embed_trickle_total_deadline(
    trickle_server: tuple[str, list[float]],
    model_catalog: ModelCatalog,
) -> None:
    endpoint, requests = trickle_server
    timeout = 0.25
    started = time.monotonic()
    with pytest.raises(EmbeddingAPIError, match="exceeded the deadline") as error:
        gemini.embed(
            ["hello"],
            "RETRIEVAL_DOCUMENT",
            catalog=model_catalog,
            endpoint=endpoint,
            timeout_s=timeout,
            api_key=API_KEY,
            now=_now,
        )
    elapsed = time.monotonic() - started
    assert isinstance(error.value.__cause__, httpx.ReadTimeout)
    assert len(requests) == 1
    assert timeout <= elapsed < timeout + 0.2
    assert elapsed < 2


def test_embed_compressed_trickle_deadline(
    model_catalog: ModelCatalog,
) -> None:
    timeout = 0.2
    with embedding_server(compressed=True) as (endpoint, requests):
        started = time.monotonic()
        with pytest.raises(EmbeddingAPIError, match="exceeded the deadline") as error:
            gemini.embed(
                ["hello"],
                "RETRIEVAL_DOCUMENT",
                catalog=model_catalog,
                endpoint=endpoint,
                timeout_s=timeout,
                api_key=API_KEY,
                now=_now,
            )
        elapsed = time.monotonic() - started
        assert isinstance(error.value.__cause__, httpx.ReadTimeout)
        assert len(requests) == 1
        assert timeout <= elapsed < timeout + 0.2
        assert elapsed < 2


@pytest.mark.parametrize("framing", ["extension", "trailer"])
def test_embed_framing_drip_deadline(
    framing: str,
    model_catalog: ModelCatalog,
) -> None:
    timeout = 0.2
    framing_started = threading.Event()
    with embedding_server(framing=framing, framing_started=framing_started) as (
        endpoint,
        requests,
    ):
        started = time.monotonic()
        with pytest.raises(EmbeddingAPIError, match="exceeded the deadline") as error:
            gemini.embed(
                ["hello"],
                "RETRIEVAL_DOCUMENT",
                catalog=model_catalog,
                endpoint=endpoint,
                timeout_s=timeout,
                api_key=API_KEY,
                now=_now,
            )
        elapsed = time.monotonic() - started
        assert isinstance(error.value.__cause__, httpx.ReadTimeout)
        assert len(requests) == 1
        assert framing_started.is_set()
        assert timeout <= elapsed < timeout + 0.2
        assert elapsed < 2


@pytest.mark.parametrize("chunked", [False, True])
def test_embed_gzip_response_round_trip(chunked: bool) -> None:
    with embedding_server(compressed=True, chunked=chunked, drip=False) as (endpoint, requests):
        result = build_provider(endpoint=endpoint).embed_batch(["hello"])
        np.testing.assert_array_equal(result, np.ones((1, DIM), dtype=np.float32))
        assert len(requests) == 1


@pytest.mark.parametrize("status", [400, 429])
def test_embed_slow_error_body_preserves_status(status: int, model_catalog: ModelCatalog) -> None:
    from base.host.net import resilience

    timeout = 0.3
    with embedding_server(error_status=status, drip=False) as (endpoint, requests):
        started = time.monotonic()
        with pytest.raises(EmbeddingAPIError, match=f"Gemini embed HTTP {status}") as error:
            gemini.embed(
                ["hello"],
                "RETRIEVAL_DOCUMENT",
                catalog=model_catalog,
                endpoint=endpoint,
                timeout_s=timeout,
                api_key=API_KEY,
                now=_now,
            )
        elapsed = time.monotonic() - started
        assert isinstance(error.value.__cause__, httpx.HTTPStatusError)
        status_error = error.value.__cause__
        assert status_error.response.status_code == status
        assert resilience.extract_retry_after(status_error) == 7.0
        assert not status_error.response.is_stream_consumed
        assert len(requests) == 1
        assert elapsed < 0.25


def test_sync_embed_slow_resolver_deadline(model_catalog: ModelCatalog) -> None:
    finished = threading.Event()
    resolver_calls: list[str] = []

    def slow_resolve(host: str) -> None:
        resolver_calls.append(host)
        try:
            time.sleep(0.5)
        finally:
            finished.set()

    class _SlowResolverTransport(httpx.AsyncBaseTransport):
        @override
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.get_running_loop().run_in_executor(None, slow_resolve, request.url.host)
            return httpx.Response(200)

    with embedding_server(drip=False) as (endpoint, requests):
        started = time.monotonic()
        try:
            with pytest.raises(EmbeddingAPIError, match="exceeded the deadline") as error:
                gemini.embed(
                    ["hello"],
                    "RETRIEVAL_DOCUMENT",
                    catalog=model_catalog,
                    endpoint=endpoint.replace("127.0.0.1", "resolver.test"),
                    timeout_s=0.1,
                    api_key=API_KEY,
                    transport=_SlowResolverTransport(),
                    now=_now,
                )
            elapsed = time.monotonic() - started
            assert isinstance(error.value.__cause__, httpx.ReadTimeout)
            assert resolver_calls == ["resolver.test"]
            assert not requests
            assert 0.1 <= elapsed < 0.3
            assert not finished.is_set()
        finally:
            assert finished.wait(timeout=2)


def test_metadata_descriptor_is_the_provider_declaration() -> None:
    descriptor = get_descriptor("gemini")
    assert descriptor.name == GeminiEmbeddingProvider.name
    assert descriptor.dim == GeminiEmbeddingProvider.dim
    assert descriptor.fingerprint == GeminiEmbeddingProvider.fingerprint


def test_unknown_metadata_provider_fails_fast() -> None:
    with pytest.raises(ValueError, match="unknown embedding provider"):
        get_descriptor("unknown-provider")
