# meiva:note
# Gemini Embedding 2 adapter for the memory-indexer daemon.
#
# The wire protocol (endpoint, payload, auth header, response validation,
# single attempt under one cancellation deadline) lives in `base.embeddings.gemini`
# so `memory-indexer` and `memory-search` share one implementation without
# pulling `meiva_harness` billing into `meiva_meta_harness`. This module adds
# the indexer's sync wrapper (`run_sync`) and usage-ledger accounting
# (`ModelCatalog` + `log_usage_fields`).

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

import httpx
import numpy as np

from base.api_contracts.harness.model.embedding_space import GEMINI_FINGERPRINT, GEMINI_NAME
from base.embeddings.gemini import (
    DIM as DIM,
)
from base.embeddings.gemini import (
    ENDPOINT as ENDPOINT,
)
from base.embeddings.gemini import (
    MODEL_ID as MODEL_ID,
)
from base.embeddings.gemini import (
    api_key_or_raise,
    billing_tokens,
    build_payload,
    post_attempt_once,
    vectors_from_body,
)
from base.embeddings.sync_call import run_sync
from base.embeddings.vectors import EmbeddingAPIError
from meiva_harness.lm.catalog import ModelCatalog

__all__ = [
    "DIM",
    "ENDPOINT",
    "MODEL_ID",
    "GeminiEmbeddingProvider",
    "embed",
    "post_attempt_once",
]


def _emit_billing(
    tok_in: int,
    *,
    catalog: ModelCatalog,
    now: datetime,
) -> None:
    """Record usage for a completed request before validating its vectors."""
    from meiva_harness.lm.usage import UsageFields, log_usage_fields

    _ = log_usage_fields(
        model=MODEL_ID,
        fields=UsageFields(tok_in=tok_in, tok_out=0),
        usage_kind="embedding",
        catalog=catalog,
        now=now,
    )


def embed(
    texts: list[str],
    task_type: str,
    *,
    catalog: ModelCatalog,
    timeout_s: float,
    api_key: str | None,
    endpoint: str = ENDPOINT,
    transport: httpx.AsyncBaseTransport | None = None,
    now: Callable[[], datetime],
) -> np.ndarray:
    """Single batched `batchEmbedContents` call; returns (N, DIM) float32.

    `task_type` is RETRIEVAL_DOCUMENT or RETRIEVAL_QUERY — Gemini uses
    different internal projections for docs vs queries to improve
    retrieval quality.
    """
    if not texts:
        return np.empty((0, DIM), dtype=np.float32)
    headers = {"x-goog-api-key": api_key_or_raise(api_key)}
    payload = build_payload(texts, task_type)

    def bill(body: object) -> None:
        _emit_billing(billing_tokens(body), catalog=catalog, now=now())

    async def _attempt() -> object:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            return await post_attempt_once(client, endpoint, timeout_s, headers, payload, bill)

    try:
        body = run_sync(_attempt)
    except httpx.HTTPError as exc:
        raise EmbeddingAPIError(f"Gemini embed failed: {exc!r}") from exc
    return vectors_from_body(body, texts)


class GeminiEmbeddingProvider:
    """`EmbeddingProvider` for Gemini Embedding 2 (text mode).

    Owns the endpoint, payload, auth, dim and shape validation via
    `base.embeddings.gemini`. The service root supplies the catalog used by
    accounting.
    """

    name = GEMINI_NAME
    model_id = MODEL_ID
    dim = DIM
    fingerprint = GEMINI_FINGERPRINT
    """Identifies this provider's semantic space for the indexer's
    per-row reconcile — any change (provider, model, dim) re-embeds the
    whole index."""

    def __init__(
        self,
        catalog: ModelCatalog,
        *,
        timeout_s: float,
        api_key: str | None,
        endpoint: str = ENDPOINT,
        transport: httpx.AsyncBaseTransport | None = None,
        now: Callable[[], datetime],
    ) -> None:
        self._catalog = catalog
        self._timeout_s = timeout_s
        self._api_key = api_key
        self._endpoint = endpoint
        self._transport = transport
        self._now = now

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        """Batch embed markdown file contents for indexing. (N, DIM) float32."""
        return embed(
            texts,
            task_type="RETRIEVAL_DOCUMENT",
            catalog=self._catalog,
            timeout_s=self._timeout_s,
            api_key=self._api_key,
            endpoint=self._endpoint,
            transport=self._transport,
            now=self._now,
        )
