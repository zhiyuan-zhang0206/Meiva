# meiva:note
# Single provider constructor for the memory indexer (Gemini Embedding 2).
# Unknown names fail fast so stale configuration never runs silently.

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import httpx

from base.embeddings.vectors import EmbeddingProvider
from meiva_harness.derived.memory_indexer.embeddings import gemini
from meiva_harness.lm.catalog import ModelCatalog


def get_provider(
    name: str = gemini.GeminiEmbeddingProvider.name,
    *,
    catalog: ModelCatalog,
    timeout_s: float,
    api_key: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: Callable[[], datetime],
) -> EmbeddingProvider:
    if name != gemini.GeminiEmbeddingProvider.name:
        raise ValueError(
            f"unknown embedding provider {name!r} (known: {gemini.GeminiEmbeddingProvider.name})"
        )
    return gemini.GeminiEmbeddingProvider(
        catalog,
        timeout_s=timeout_s,
        api_key=api_key,
        transport=transport,
        now=now,
    )
