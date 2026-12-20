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

from base.lm.catalog import ModelCatalog
from services.derived.embeddinggemma import client as embeddinggemma
from services.derived.embeddinggemma.contract import DEFAULT_PORT
from services.derived.embeddinggemma.placement import client_target
from services.derived.embeddinggemma.vectors import EmbeddingProvider
from services.derived.memory_indexer.embeddings import gemini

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


def embeddinggemma_config(
    name: str,
    *,
    endpoint: str | None,
    model: str | None,
    revision: str | None,
    api_key: str | None,
    placement_host: str = "",
    placement_port: int = DEFAULT_PORT,
    self_host: str = "",
) -> embeddinggemma.EmbeddingGemmaConfig | None:
    # meiva:note
    # Validate the selected backend's raw configuration without touching the network. The
    # launch-spec values supply the endpoint, model locator and revision; an explicit value
    # always wins.
    if name != embeddinggemma.NAME:
        return None
    endpoint, model = client_target(
        endpoint=endpoint,
        model=model,
        host=placement_host,
        port=placement_port,
        self_host=self_host,
    )
    if endpoint is None or model is None or revision is None:
        raise ValueError(
            "embeddinggemma requires its endpoint, model locator and revision from the launch "
            "spec: --embedding-url, --embedding-model and --embedding-revision on the "
            "memory-indexer sidecar (from host.json deploy.embedding)"
        )
    return embeddinggemma.EmbeddingGemmaConfig(endpoint, model, revision, api_key)
