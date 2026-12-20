# meiva:note
# One switch selects the embedding provider.
#
# `get_provider()` is the single entry point: the indexer daemon (document
# batch path) and the gateway search endpoint (async query path) both take
# their provider from here, keyed by the name supplied by the composition root
# (`MEIVA_EMBEDDING_BACKEND`, default `gemini`). Unknown names fail fast — an
# unrecognized value raises ValueError naming the known providers instead of
# silently falling back to Gemini (a typo would otherwise keep the old
# provider while the user believes the switch happened).
#
# Each call returns a fresh provider holding the root's captured inputs; construction does no
# network I/O. Gemini alone uses the model catalog for accounting.
# The shared embedding-space contract supplies dimension and fingerprint independently.

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import httpx

from base.embeddings import client as embeddinggemma
from base.embeddings.vectors import EmbeddingProvider
from meiva_harness.derived.memory_indexer.embeddings import gemini
from meiva_harness.lm.catalog import ModelCatalog

type _ProviderEntry = Callable[
    [
        ModelCatalog,
        float,
        str | None,
        httpx.AsyncBaseTransport | None,
        embeddinggemma.EmbeddingGemmaConfig | None,
        Callable[[], datetime],
    ],
    EmbeddingProvider,
]


def _require_gemma(
    config: embeddinggemma.EmbeddingGemmaConfig | None,
) -> embeddinggemma.EmbeddingGemmaConfig:
    if config is None:
        raise ValueError("embeddinggemma requires its endpoint, model and revision configuration")
    return config


PROVIDERS: dict[str, _ProviderEntry] = {
    gemini.GeminiEmbeddingProvider.name: (
        lambda catalog, timeout_s, api_key, transport, _config, now: gemini.GeminiEmbeddingProvider(
            catalog, timeout_s=timeout_s, api_key=api_key, transport=transport, now=now
        )
    ),
    embeddinggemma.NAME: (
        lambda _catalog, timeout_s, _api_key, transport, config, _now: (
            embeddinggemma.EmbeddingGemmaProvider(
                _require_gemma(config), timeout_s=timeout_s, transport=transport
            )
        )
    ),
}


def _provider_entry(name: str) -> _ProviderEntry:
    try:
        return PROVIDERS[name]
    except KeyError:
        known = ", ".join(sorted(PROVIDERS))
        raise ValueError(f"unknown embedding provider {name!r} (known: {known})") from None


# meiva:note
# Construct the provider `name` selects (the root read it from `MEIVA_EMBEDDING_BACKEND`);
# unknown names fail fast.
def get_provider(
    name: str,
    *,
    catalog: ModelCatalog,
    timeout_s: float,
    api_key: str | None,
    transport: httpx.AsyncBaseTransport | None = None,
    embeddinggemma_config: embeddinggemma.EmbeddingGemmaConfig | None = None,
    now: Callable[[], datetime],
) -> EmbeddingProvider:
    ctor = _provider_entry(name)
    return ctor(
        catalog,
        timeout_s,
        api_key,
        transport,
        embeddinggemma_config,
        now,
    )
