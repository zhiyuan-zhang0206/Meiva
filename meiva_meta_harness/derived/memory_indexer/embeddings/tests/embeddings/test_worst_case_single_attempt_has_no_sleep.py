from __future__ import annotations

import asyncio
import threading
from typing import override

import httpx
import numpy as np
import pytest

from base.embeddings.vectors import EmbeddingAPIError
from meiva_meta_harness.derived.memory_indexer.embeddings.gemini import DIM
from meiva_meta_harness.derived.memory_indexer.embeddings.tests.test_embeddings import (
    build_provider,
    embedding_server,
)
from meiva_meta_harness.derived.memory_indexer.embeddings.tests.test_embeddings import (
    trickle_server as trickle_server,
)


def test_embed_trickle_total_deadline(trickle_server: tuple[str, list[float]]) -> None:
    endpoint, requests = trickle_server
    timeout = 0.25
    with pytest.raises(EmbeddingAPIError, match="exceeded the deadline") as error:
        build_provider(endpoint=endpoint, timeout_s=timeout).embed_batch(["hello"])
    assert isinstance(error.value.__cause__, httpx.ReadTimeout)
    assert len(requests) == 1


def test_embed_gzip_response_round_trip() -> None:
    with embedding_server(compressed=True, chunked=True, drip=False) as (endpoint, requests):
        result = build_provider(endpoint=endpoint).embed_batch(["hello"])
        np.testing.assert_array_equal(result, np.ones((1, DIM), dtype=np.float32))
        assert len(requests) == 1


def test_embed_slow_error_body_preserves_status() -> None:
    from base.host.net import resilience

    timeout = 0.3
    with embedding_server(error_status=429, drip=False) as (endpoint, requests):
        with pytest.raises(EmbeddingAPIError, match="Gemini embed HTTP 429") as error:
            build_provider(endpoint=endpoint, timeout_s=timeout).embed_batch(["hello"])
        assert isinstance(error.value.__cause__, httpx.HTTPStatusError)
        status_error = error.value.__cause__
        assert status_error.response.status_code == 429
        assert resilience.extract_retry_after(status_error) == 7.0
        assert not status_error.response.is_stream_consumed
        assert len(requests) == 1


def test_sync_embed_slow_resolver_deadline() -> None:
    release = threading.Event()
    finished = threading.Event()
    resolver_calls: list[str] = []

    def slow_resolve(host: str) -> None:
        resolver_calls.append(host)
        # The test releases it once the call has returned; the limit only ends a call that waits for it.
        _ = release.wait(timeout=10)
        finished.set()

    class _SlowResolverTransport(httpx.AsyncBaseTransport):
        @override
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            await asyncio.get_running_loop().run_in_executor(None, slow_resolve, request.url.host)
            return httpx.Response(200)

    with embedding_server(drip=False) as (endpoint, requests):
        try:
            with pytest.raises(EmbeddingAPIError, match="exceeded the deadline") as error:
                build_provider(
                    endpoint=endpoint.replace("127.0.0.1", "resolver.test"),
                    timeout_s=0.5,
                    transport=_SlowResolverTransport(),
                ).embed_batch(["hello"])
            assert not finished.is_set()
            assert isinstance(error.value.__cause__, httpx.ReadTimeout)
            assert resolver_calls == ["resolver.test"]
            assert not requests
        finally:
            release.set()
            assert finished.wait(timeout=2)
