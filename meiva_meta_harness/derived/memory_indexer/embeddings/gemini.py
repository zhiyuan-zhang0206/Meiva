# meiva:note
# Gemini Embedding 2 adapter for the memory-indexer daemon.
#
# The wire protocol (endpoint, payload, auth header, response validation, single attempt under one
# cancellation deadline) lives in `base.embeddings.gemini`, shared with `memory-search`. This module
# adds the sync wrapper (`run_sync`) the indexer's worker thread needs and logs each call's tokens.

from __future__ import annotations

import logging

import httpx
import numpy as np

from base.api_contracts.harness.model.embedding_space import GEMINI_FINGERPRINT, GEMINI_NAME
from base.embeddings.gemini import DIM, ENDPOINT, MODEL_ID, embed_async
from base.embeddings.sync_call import run_sync

__all__ = ["DIM", "ENDPOINT", "MODEL_ID", "GeminiEmbeddingProvider"]

_log = logging.getLogger("meiva_meta_harness.derived.memory_indexer.embeddings.gemini")


class GeminiEmbeddingProvider:
    """`EmbeddingProvider` for Gemini Embedding 2 (text mode)."""

    name = GEMINI_NAME
    model_id = MODEL_ID
    dim = DIM
    fingerprint = GEMINI_FINGERPRINT
    """Identifies this provider's semantic space for the indexer's
    per-row reconcile — any change (provider, model, dim) re-embeds the
    whole index."""

    def __init__(
        self,
        *,
        timeout_s: float,
        api_key: str | None,
        endpoint: str = ENDPOINT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._timeout_s = timeout_s
        self._api_key = api_key
        self._endpoint = endpoint
        self._transport = transport

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        """Batch embed markdown file contents for indexing. (N, DIM) float32."""
        embedded = run_sync(
            lambda: embed_async(
                texts,
                task_type="RETRIEVAL_DOCUMENT",
                timeout_s=self._timeout_s,
                api_key=self._api_key,
                endpoint=self._endpoint,
                transport=self._transport,
            )
        )
        if embedded.tokens is None:
            _log.warning(
                "[indexer] embedded texts=%d tokens unknown, reported usage %r model=%s",
                len(texts),
                embedded.usage,
                MODEL_ID,
            )
        else:
            _log.info(
                "[indexer] embedded texts=%d tokens=%d model=%s",
                len(texts),
                embedded.tokens,
                MODEL_ID,
            )
        return embedded.vectors
