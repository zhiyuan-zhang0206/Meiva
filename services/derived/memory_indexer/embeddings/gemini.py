# meiva:note
# Gemini Embedding 2 adapter — direct REST over httpx.
#
# The Gemini implementation of the `EmbeddingProvider` contract. This is
# a thin wrapper over the
# Gemini Developer API `batchEmbedContents` endpoint, moved verbatim from
# the pre-abstraction `services/derived/memory_indexer/embedder.py` — the wire
# contract (endpoint, payload, auth header, dim, shape validation) is
# pinned by `services/derived/memory_indexer/embeddings/tests/test_embeddings.py`.
#
# Deliberately does NOT use the `google-genai` SDK: importing it eagerly
# pulls an MCP + ASGI (starlette / uvicorn) + aiohttp stack into the
# process (~50 MB resident) for what is a single HTTPS POST. This module
# runs inside the always-on memory-indexer daemon, and the same import is
# lazily pulled into the gateway on the first `meiva.memory.search`, so that
# weight is paid for the life of both processes. `httpx` is already a core
# dependency. `google-genai` stays installed for `meiva._understand` (media)
# and `langchain-google-genai` (LLM factory), but nothing on the
# indexer / gateway path imports it now.
#
# The usage ledger boundary is loaded only when a response reports billing tokens.
#
# The API key, the per-attempt timeout and the endpoint are values the caller passes in: the
# memory-indexer root reads `GEMINI_API_KEY` from the host credentials file named by
# `--credentials-file` and the timeout from `--embed-timeout` once, and nothing in this module
# reads configuration.
#
# No module-level httpx client: AsyncClient belongs to its event loop, and this
# module runs in the daemon, gateway and per-test loops. The sync path runs its
# own loop per call via run_sync with a fresh AsyncClient; it requires a thread
# without a running event loop. The call runs under one cancellation deadline,
# including headers and compressed body/framing reads. Loop shutdown leaves
# stalled DNS threads to finish in the background. Error statuses are raised at
# headers, before reading the body, preserving the status and Retry-After.

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import datetime

import httpx
import numpy as np
from pydantic import BaseModel, Field, ValidationError

from base.host.boundary.untyped import object_of
from base.lm.catalog import ModelCatalog
from services.derived.memory_indexer.embeddings.base import EmbeddingAPIError
from services.derived.memory_indexer.embeddings.sync_call import run_sync

MODEL_ID = "gemini-embedding-2"
DIM = 3072
"""3072-dim for Gemini Embedding 2 (text mode). Not reduced —
12 KB/file is more than enough for memory pool scale (<10k files)."""

# Gemini Developer API (mldev). The google-genai SDK targets exactly this
# host / version / endpoint for an api-key client; this replicates that
# wire call. `models/<id>` is the resource name the endpoint expects.
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL_ID}:batchEmbedContents"
# Per-call timeout is configurable (`--embed-timeout`, an earlier task G8). Each call
# makes one HTTP attempt under that deadline; the indexer's patrol retries the
# remaining dirty paths on its next pass.


def _api_key(api_key: str | None) -> str:
    if api_key is None:
        raise EmbeddingAPIError(
            "GEMINI_API_KEY not set — add GEMINI_API_KEY=<key> to the host credentials file "
            "named by host.json `credentials_file`, pass that absolute path to the "
            "memory-indexer sidecar with `--credentials-file`, and restart the sidecar"
        )
    return api_key


def _payload(texts: list[str], task_type: str) -> dict[str, object]:
    """The batchEmbedContents request body — one request per text."""
    return {
        "requests": [
            {
                "model": f"models/{MODEL_ID}",
                "content": {"parts": [{"text": t}]},
                "taskType": task_type,
                "outputDimensionality": DIM,
            }
            for t in texts
        ]
    }


class _Embedding(BaseModel):
    values: list[float]


class _EmbedResponse(BaseModel):
    embeddings: list[_Embedding] | None = None


class _Usage(BaseModel):
    prompt_tokens: int | None = Field(default=None, alias="promptTokenCount")


class _BillingView(BaseModel):
    usage: _Usage | None = Field(default=None, alias="usageMetadata")


def _vectors_from_body(body: object, texts: list[str]) -> np.ndarray:
    """Validate the response shape and return (N, DIM) float32."""
    try:
        response = _EmbedResponse.model_validate(body)
        vectors = np.array([e.values for e in response.embeddings or []], dtype=np.float32)
    except (ValidationError, ValueError) as exc:
        raise EmbeddingAPIError(f"malformed embed response: {exc!r}") from exc
    if vectors.shape != (len(texts), DIM):
        raise EmbeddingAPIError(f"unexpected shape {vectors.shape}, expected ({len(texts)}, {DIM})")
    return vectors


def _billing_tokens(body: object) -> int:
    try:
        usage = _BillingView.model_validate(body).usage
    except ValidationError as exc:
        raise EmbeddingAPIError(f"malformed embed response: {exc!r}") from exc
    return (usage.prompt_tokens if usage is not None else None) or 0


def _emit_billing(
    tok_in: int,
    *,
    catalog: ModelCatalog,
    now: datetime,
) -> None:
    """Record usage for a completed request before validating its vectors."""
    from base.lm.usage import UsageFields, log_usage_fields

    _ = log_usage_fields(
        model=MODEL_ID,
        fields=UsageFields(tok_in=tok_in, tok_out=0),
        usage_kind="embedding",
        catalog=catalog,
        now=now,
    )


async def post_attempt_once(
    client: httpx.AsyncClient,
    endpoint: str,
    timeout_s: float,
    headers: dict[str, str],
    payload: dict[str, object],
    on_success: Callable[[object], None],
) -> object:
    """Run one HTTP attempt under the shared cancellation deadline."""
    received = False
    try:
        async with asyncio.timeout(timeout_s):
            async with client.stream("POST", endpoint, json=payload, headers=headers) as response:
                # Classify at headers: a slow error body must not hide the status
                # or Retry-After behind a retryable timeout.
                if not response.is_success:
                    raise httpx.HTTPStatusError(
                        f"Gemini embed HTTP {response.status_code}",
                        request=response.request,
                        response=response,
                    )
                body = object_of(json.loads, await response.aread())
                received = True
                on_success(body)
                return body
    except (TimeoutError, httpx.HTTPError) as exc:
        if received:
            raise EmbeddingAPIError(
                "Gemini response received before local completion failed"
            ) from exc
        if isinstance(exc, httpx.HTTPError):
            raise
        # The HTTP classifier retries transport errors, not builtin TimeoutError.
        raise httpx.ReadTimeout(f"embed attempt exceeded the deadline of {timeout_s}s") from exc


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

    Each text becomes its own request in the batch (`requests[].content`
    = a single text part), so N texts yield N independent embeddings in
    order.
    """
    if not texts:
        return np.empty((0, DIM), dtype=np.float32)
    headers = {"x-goog-api-key": _api_key(api_key)}
    payload = _payload(texts, task_type)

    def bill(body: object) -> None:
        _emit_billing(_billing_tokens(body), catalog=catalog, now=now())

    async def _attempt() -> object:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            return await post_attempt_once(client, endpoint, timeout_s, headers, payload, bill)

    def _call() -> object:
        return run_sync(_attempt)

    try:
        body = _call()
    except httpx.HTTPError as exc:
        raise EmbeddingAPIError(f"Gemini embed failed: {exc!r}") from exc
    return _vectors_from_body(body, texts)


class GeminiEmbeddingProvider:
    """`EmbeddingProvider` for Gemini Embedding 2 (text mode).

    Owns the endpoint, payload, auth, dim and shape validation. The service
    root supplies the catalog used by accounting.
    """

    name = "gemini"
    model_id = MODEL_ID
    dim = DIM
    fingerprint = f"{name}:{MODEL_ID}:dim={DIM}"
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
