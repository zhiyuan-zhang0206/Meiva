# meiva:note
# Gemini Embedding 2 REST protocol — shared by `memory-indexer` (batch document
# indexing) and `memory-search` (single-hop async query embedding).
#
# Deliberately does NOT use the `google-genai` SDK: importing it eagerly pulls
# an MCP + ASGI + aiohttp stack (~50 MB resident) for what is a single HTTPS
# POST. Every call makes one HTTP attempt under one cancellation deadline
# (headers, compressed body, and framing), classifying error statuses at headers
# before reading bodies so status and Retry-After stay intact.

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

import httpx
import numpy as np
from pydantic import BaseModel, ValidationError

from base.api_contracts.harness.model.embedding_space import GEMINI_DIM as DIM
from base.api_contracts.harness.model.embedding_space import GEMINI_FINGERPRINT, GEMINI_NAME
from base.api_contracts.harness.model.embedding_space import GEMINI_MODEL_ID as MODEL_ID
from base.embeddings.vectors import EmbeddingAPIError, has_direction, row_vectors
from base.host.boundary.json_values import is_object_dict, token_count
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
    """The batchEmbedContents request body — one request per text.

    A lone surrogate, which a YAML escape can put into a description, has no UTF-8 form and is
    sent as `?`."""
    return {
        "requests": [
            {
                "model": f"models/{MODEL_ID}",
                "content": {"parts": [{"text": t.encode("utf-8", "replace").decode("utf-8")}]},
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


@dataclass(frozen=True, slots=True)
class Embedded:
    """The vectors of one call, and the tokens it was billed for: None when `usage`, the
    provider's own figures, does not say. The vectors are paid for and stand without it."""

    vectors: np.ndarray
    tokens: int | None
    usage: object


def vectors_from_body(body: object, texts: list[str]) -> np.ndarray:
    """Validate the response shape and return (N, DIM) float32."""
    try:
        response = _EmbedResponse.model_validate(body)
        vectors = np.array([e.values for e in response.embeddings or []], dtype=np.float32)
    except (ValidationError, ValueError) as exc:
        raise EmbeddingAPIError(f"malformed embed response: {exc!r}") from exc
    if vectors.shape != (len(texts), DIM):
        raise EmbeddingAPIError(f"unexpected shape {vectors.shape}, expected ({len(texts)}, {DIM})")
    if not has_direction(vectors):
        raise EmbeddingAPIError("Gemini returned a zero or non-finite vector")
    return vectors


def _embedded(body: object, texts: list[str]) -> Embedded:
    vectors = vectors_from_body(body, texts)
    usage = body.get("usageMetadata") if is_object_dict(body) else None
    return Embedded(
        vectors,
        token_count(usage.get("promptTokenCount")) if is_object_dict(usage) else None,
        usage,
    )


def _json_body(raw: bytes) -> object:
    try:
        return object_of(json.loads, raw)
    except ValueError as exc:
        raise EmbeddingAPIError(f"malformed embed response: {exc!r}") from exc


async def post_attempt_once(
    client: httpx.AsyncClient,
    endpoint: str,
    timeout_s: float,
    headers: dict[str, str],
    payload: dict[str, object],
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
                raw = await response.aread()
                received = True
                return _json_body(raw)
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
) -> Embedded:
    """Single async `batchEmbedContents` call; its vectors are (N, DIM) float32."""
    if not texts:
        return Embedded(np.empty((0, DIM), dtype=np.float32), 0, None)
    headers = {"x-goog-api-key": api_key_or_raise(api_key)}
    payload = build_payload(texts, task_type)
    try:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            body = await post_attempt_once(client, endpoint, timeout_s, headers, payload)
    except httpx.HTTPError as exc:
        raise EmbeddingAPIError(f"Gemini embed failed: {exc!r}") from exc
    return _embedded(body, texts)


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
        """Embed one search query and return its (DIM,) float32 vector."""
        embedded = await embed_async(
            [text],
            task_type="RETRIEVAL_QUERY",
            timeout_s=self._timeout_s,
            api_key=self._api_key,
            endpoint=self._endpoint,
            transport=self._transport,
        )
        return row_vectors(embedded.vectors)[0]
