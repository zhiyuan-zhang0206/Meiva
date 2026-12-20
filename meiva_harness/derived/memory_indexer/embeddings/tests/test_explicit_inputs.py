from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from meiva_harness.derived.memory_indexer.embeddings.gemini import DIM, GeminiEmbeddingProvider
from meiva_harness.derived.memory_indexer.embeddings.tests.test_embeddings import AsyncClient
from meiva_harness.lm.catalog import ModelCatalog


def _now() -> datetime:
    return datetime(2026, 8, 17, tzinfo=UTC)


def test_two_providers_use_their_own_key_and_timeout(model_catalog: ModelCatalog) -> None:
    fake = AsyncClient(vectors=[[1.0] * DIM])
    one = GeminiEmbeddingProvider(
        model_catalog,
        timeout_s=1.25,
        api_key="first-key",
        transport=fake,
        now=_now,
    )
    two = GeminiEmbeddingProvider(
        model_catalog,
        timeout_s=2.5,
        api_key="second-key",
        transport=fake,
        now=_now,
    )
    np.testing.assert_equal(one.embed_batch([]).shape, (0, DIM))
    assert fake.calls == []
    one.embed_batch(["first"])
    two.embed_batch(["second"])
    one.embed_batch(["again"])
    assert [(call["headers"]["x-goog-api-key"], call["timeout"]) for call in fake.calls] == [
        ("first-key", 1.25),
        ("second-key", 2.5),
        ("first-key", 1.25),
    ]
