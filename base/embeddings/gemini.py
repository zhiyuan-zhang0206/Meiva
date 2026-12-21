# meiva:note
# Gemini Embedding 2 REST protocol — shared by `memory-indexer` (batch document
# indexing with billing) and `memory-search` (single-hop async query embedding).
#
# Deliberately does NOT use the `google-genai` SDK: importing it eagerly pulls
# an MCP + ASGI + aiohttp stack (~50 MB resident) for what is a single HTTPS
# POST. Every call makes one HTTP attempt under one cancellation deadline
# (headers, compressed body, and framing), classifying error statuses at headers
# before reading bodies so status and Retry-After stay intact.

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable

import httpx
import numpy as np
from pydantic import BaseModel, Field, ValidationError

from base.api_contracts.harness.model.embedding_space import GEMINI_DIM as DIM
from base.api_contracts.harness.model.embedding_space import GEMINI_FINGERPRINT, GEMINI_NAME
from base.api_contracts.harness.model.embedding_space import GEMINI_MODEL_ID as MODEL_ID
from base.embeddings.vectors import EmbeddingAPIError, row_vectors
from base.host.boundary.untyped import object_of

# Gemini Developer API (mldev). The google-genai SDK targets exactly this
# host / version / endpoint for an api-key client; this replicates that
# wire call. `models/<id>` is the resource name the endpoint expects.
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL_ID}:batchEmbedContents"


def api_key_or_raise(api_key: str | None) -> str:
    if api_key is None:
        raise EmbeddingAPIError(
            "GEMINI_API_KEY not set — add GEMINI_API_KEY=<key> to the host credentials file "
            "named by host.json `credentials_file`, pass that absolute path to the "
            "memory-indexer sidecar with `--credentials-file`, and restart the sidecar"
        )
    return api_key


def build_payload(texts: list[str], task_type: str) -> dict[str, object]:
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


def vectors_from_body(body: object, texts: list[str]) -> np.ndarray:
    """Validate the response shape and return (N, DIM) float32."""
    try:
        response = _EmbedResponse.model_validate(body)
        vectors = np.array([e.values for e in response.embeddings or []], dtype=np.float32)
    except (ValidationError, ValueError) as exc:
        raise EmbeddingAPIError(f"malformed embed response: {exc!r}") from exc
    if vectors.shape != (len(texts), DIM):
        raise EmbeddingAPIError(f"unexpected shape {vectors.shape}, expected ({len(texts)}, {DIM})")
    return vectors


def billing_tokens(body: object) -> int:
    try:
        usage = _BillingView.model_validate(body).usage
    except ValidationError as exc:
        raise EmbeddingAPIError(f"malformed embed response: {exc!r}") from exc
    return (usage.prompt_tokens if usage is not None else None) or 0


async def post_attempt_once(
    client: httpx.AsyncClient,
    endpoint: str,
    timeout_s: float,
    headers: dict[str, str],
    payload: dict[str, object],
    on_success: Callable[[object], None] | None = None,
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
                if on_success is not None:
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


async def embed_async(
    texts: list[str],
    task_type: str,
    *,
    timeout_s: float,
    api_key: str | None,
    endpoint: str = ENDPOINT,
    transport: httpx.AsyncBaseTransport | None = None,
    on_success: Callable[[object], None] | None = None,
) -> np.ndarray:
    """Single async `batchEmbedContents` call; returns (N, DIM) float32."""
    if not texts:
        return np.empty((0, DIM), dtype=np.float32)
    headers = {"x-goog-api-key": api_key_or_raise(api_key)}
    payload = build_payload(texts, task_type)
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            body = await post_attempt_once(
                client, endpoint, timeout_s, headers, payload, on_success
            )
    except httpx.HTTPError as exc:
        raise EmbeddingAPIError(f"Gemini embed failed: {exc!r}") from exc
    return vectors_from_body(body, texts)


class GeminiQueryEmbedder:
    """Async single-query embedder for Gemini Embedding 2 (`RETRIEVAL_QUERY`)."""

    name = GEMINI_NAME
    model_id = MODEL_ID
    dim = DIM
    fingerprint = GEMINI_FINGERPRINT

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

    async def embed_query_async(self, text: str) -> np.ndarray:
        """Embed one search query and return a finite non-zero (DIM,) float32 vector."""
        vectors = await embed_async(
            [text],
            task_type="RETRIEVAL_QUERY",
            timeout_s=self._timeout_s,
            api_key=self._api_key,
            endpoint=self._endpoint,
            transport=self._transport,
        )
        if not np.all(np.isfinite(vectors)):
            raise EmbeddingAPIError("Gemini query embedding must be finite")
        vector = row_vectors(vectors)[0]
        if float(np.linalg.norm(vector)) == 0.0:
            raise EmbeddingAPIError("Gemini returned a zero query vector")
        return vector
