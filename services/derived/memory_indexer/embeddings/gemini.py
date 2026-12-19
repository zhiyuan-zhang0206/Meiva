# meiva:note
# Gemini Embedding 2 adapter — direct REST over httpx.
#
# The Gemini implementation of the `EmbeddingProvider` contract. This is
# a thin wrapper over the
# Gemini Developer API `batchEmbedContents` endpoint, moved verbatim from
# the pre-abstraction `services/derived/memory_indexer/embedder.py` — the wire
# contract (endpoint, payload, auth header, retry policies, dim, shape
# validation) is unchanged, pinned by `services/derived/memory_indexer/embeddings/tests/test_embeddings.py`.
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
# The usage receipt boundary is loaded only by a configured billing path.
#
# The API key, the per-attempt timeout and the endpoint are values the caller passes in: the
# memory-indexer root reads `GEMINI_API_KEY` from the host credentials file named by
# `--credentials-file` and the timeout from `--embed-timeout` once, and nothing in this module
# reads configuration.
#
# No module-level httpx client: AsyncClient belongs to its event loop, and this
# module runs in the daemon, gateway and per-test loops. The sync path runs its
# own loop per attempt via asyncio.run with a fresh AsyncClient; it requires a
# thread without a running event loop. Async callers use embed_query_async where
# available, or a worker thread for the sync batch API. Both paths share the
# same cancellation deadline for each attempt, including headers and compressed
# body/framing reads. Sync loop shutdown leaves stalled DNS threads to finish in
# the background. Error statuses are classified at headers, before reading the
# body, preserving permanent failures and Retry-After.

from __future__ import annotations

import asyncio
import json
import random
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from contextlib import nullcontext
from datetime import datetime

import httpx
import numpy as np
from pydantic import BaseModel, Field, ValidationError

from base.api_contracts.usage import (
    ReceiptStagingUnavailableError,
    ReserveUsageReceipt,
    ScheduledUsageReceipt,
    ScheduleUsageReceipt,
    UsageLedgerEntry,
    UsageReceiptSubmitter,
)
from base.host.boundary.untyped import object_of
from base.host.net.resilience import (
    MAX_RETRY_AFTER_RESPECT_S,
    ExponentialBackoff,
    Policy,
    aretry_jittered,
    http_classifier,
    retry_asleep,
    retry_jittered,
    retry_sleep,
)
from base.lm.catalog import ModelCatalog
from services.derived.memory_indexer.embeddings.base import EmbeddingAPIError, row_vectors
from services.derived.memory_indexer.embeddings.sync_call import run_sync

MODEL_ID = "gemini-embedding-2"
DIM = 3072
"""3072-dim for Gemini Embedding 2 (text mode). Not reduced —
12 KB/file is more than enough for memory pool scale (<10k files)."""

# Gemini Developer API (mldev). The google-genai SDK targets exactly this
# host / version / endpoint for an api-key client; this replicates that
# wire call. `models/<id>` is the resource name the endpoint expects.
ENDPOINT = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL_ID}:batchEmbedContents"
# Per-request timeout is configurable (`--embed-timeout`, an earlier task G8).
# The daemon derives its liveness ceiling from the full document-batch
# retry budget below, including Retry-After and jitter, so legitimate retries
# do not trip the healthcheck. The retry policies are module constants (R2-D) —
# two of them, split by call site, see `EMBED_POLICY` / `QUERY_EMBED_POLICY`.


# R2-D shared retry primitives (idempotent read; http_classifier makes
# 4xx permanent and 429/5xx / transport retryable; Retry-After respected).
# Two policies deliberately split by call site (an earlier task/B): the two embed
# paths answer to different masters.
#
# `EMBED_POLICY` — the indexer daemon's document embeds. The daemon embeds
# once per batch and has no caller deadline, so its resilience IS the retry:
# 4 attempts, backoff 1→2→4→8s.
#
# `QUERY_EMBED_POLICY` — search query embeds on the gateway. They run inside
# the search endpoint's own deadline (memory_search_deadline_seconds, default
# 15s), so the 4-attempt schedule could spend the whole budget retrying a 429
# the caller (passive recall / an explicit meiva.memory.search) would simply
# watch expire — and the caller retries the *search*, not the embed. One
# retry with a 1s backoff still rides out a transient blip, and the caller is
# the one that decides how long a persistent outage is worth waiting for.
EMBED_POLICY = Policy(
    max_attempts=4,
    backoff=ExponentialBackoff(base=1.0, factor=2.0, cap=8.0),
    classify=http_classifier,
)
QUERY_EMBED_POLICY = Policy(
    max_attempts=2,
    backoff=ExponentialBackoff(base=1.0, factor=2.0, cap=2.0),
    classify=http_classifier,
)


# meiva:note
# Budget for one embed_batch call under `policy` (the document schedule by default).
#
# Each sync or async attempt runs under an asyncio cancellation deadline equal
# to the configured timeout. Inter-attempt sleeps allow the greater of the
# last backoff and the shared Retry-After cap, plus both jitter terms (phase
# and random span).
def worst_case_batch_seconds(timeout_seconds: float, policy: Policy = EMBED_POLICY) -> float:
    attempts = policy.max_attempts
    request_seconds = attempts * timeout_seconds
    if attempts < 2:
        return request_seconds
    last_backoff = policy.backoff(attempts - 2)
    per_sleep = max(MAX_RETRY_AFTER_RESPECT_S, last_backoff) + 2 * policy.jitter_span
    return request_seconds + (attempts - 1) * per_sleep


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
    submit_receipt: UsageReceiptSubmitter | ScheduledUsageReceipt | None,
) -> None:
    """Stage usage for a completed request before validating its vectors."""
    from base.lm.usage import UsageFields, log_usage_fields

    _ = log_usage_fields(
        model=MODEL_ID,
        fields=UsageFields(tok_in=tok_in, tok_out=0),
        usage_kind="embedding",
        catalog=catalog,
        now=now,
        submit_receipt=submit_receipt,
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
    submit_receipt: UsageReceiptSubmitter | None = None,
    timeout_s: float,
    api_key: str | None,
    endpoint: str = ENDPOINT,
    policy: Policy = EMBED_POLICY,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Callable[[float], None] = retry_sleep,
    now: Callable[[], datetime],
    rng: random.Random,
) -> np.ndarray:
    """Single batched `batchEmbedContents` call with retry; returns
    (N, DIM) float32. Raises after retries.

    `task_type` is RETRIEVAL_DOCUMENT or RETRIEVAL_QUERY — Gemini uses
    different internal projections for docs vs queries to improve
    retrieval quality.

    Each text becomes its own request in the batch (`requests[].content`
    = a single text part), so N texts yield N independent embeddings in
    order.

    Retry semantics (R2-D): `policy` is the caller's retry schedule —
    `EMBED_POLICY` for indexer documents, `QUERY_EMBED_POLICY` for search
    queries (see those constants). Backoff + jitter; 4xx is permanent
    (fails immediately), 429/5xx and transport failures retry; Retry-After
    is respected.
    """
    if not texts:
        return np.empty((0, DIM), dtype=np.float32)
    headers = {"x-goog-api-key": _api_key(api_key)}
    payload = _payload(texts, task_type)

    def bill(body: object) -> None:
        _emit_billing(
            _billing_tokens(body), catalog=catalog, now=now(), submit_receipt=submit_receipt
        )

    async def _attempt() -> object:
        async with httpx.AsyncClient(timeout=timeout_s, transport=transport) as client:
            return await post_attempt_once(client, endpoint, timeout_s, headers, payload, bill)

    def _call() -> object:
        return run_sync(_attempt)

    try:
        body = retry_jittered(policy, rng=rng, sleep=sleep)(_call)
    except httpx.HTTPError as exc:
        raise EmbeddingAPIError(
            f"Gemini embed failed after {policy.max_attempts} attempts: {exc!r}"
        ) from exc
    return _vectors_from_body(body, texts)


async def embed_async(
    texts: list[str],
    task_type: str,
    *,
    catalog: ModelCatalog,
    submit_receipt: UsageReceiptSubmitter | None = None,
    reserve_receipt: ReserveUsageReceipt | None = None,
    timeout_s: float,
    api_key: str | None,
    endpoint: str = ENDPOINT,
    policy: Policy = EMBED_POLICY,
    transport: httpx.AsyncBaseTransport | None = None,
    asleep: Callable[[float], Awaitable[None]] = retry_asleep,
    now: Callable[[], datetime],
    rng: random.Random,
) -> np.ndarray:
    """Async twin of ``embed`` — native non-blocking I/O over
    ``httpx.AsyncClient`` with ``asyncio.sleep`` backoff. Same timeout /
    retry / validation contract. The gateway's ``/api/memory/search`` uses
    this so a slow Gemini API can never freeze the event loop (2026-08-03:
    the sync version blocked the whole gateway for up to ~4.5 min per call,
    causing 13 restarts in 8h). ``policy`` carries the same call-site split
    as ``embed``: query embeds pass ``QUERY_EMBED_POLICY``."""
    if not texts:
        return np.empty((0, DIM), dtype=np.float32)
    if (submit_receipt is not None or catalog.usage_ledger is not None) and (
        reserve_receipt is None or submit_receipt is None
    ):
        raise EmbeddingAPIError(
            "async Gemini accounting requires a service-owned receipt staging slot"
        )
    try:
        with reserve_receipt() if reserve_receipt is not None else nullcontext() as schedule:
            return await _embed_async_reserved(
                texts,
                task_type,
                catalog=catalog,
                submit_receipt=submit_receipt,
                schedule_receipt=schedule,
                timeout_s=timeout_s,
                api_key=api_key,
                endpoint=endpoint,
                policy=policy,
                transport=transport,
                asleep=asleep,
                now=now,
                rng=rng,
            )
    except ReceiptStagingUnavailableError as exc:
        raise EmbeddingAPIError(str(exc)) from exc


async def _embed_async_reserved(
    texts: list[str],
    task_type: str,
    *,
    catalog: ModelCatalog,
    submit_receipt: UsageReceiptSubmitter | None,
    schedule_receipt: ScheduleUsageReceipt | None,
    timeout_s: float,
    api_key: str | None,
    endpoint: str,
    policy: Policy,
    transport: httpx.AsyncBaseTransport | None,
    asleep: Callable[[float], Awaitable[None]],
    now: Callable[[], datetime],
    rng: random.Random,
) -> np.ndarray:
    headers = {"x-goog-api-key": _api_key(api_key)}
    payload = _payload(texts, task_type)
    staged: list[Future[None]] = []

    def schedule(
        entry: UsageLedgerEntry, write: UsageReceiptSubmitter, observe: Callable[[], None]
    ) -> Future[None]:
        if schedule_receipt is None:
            raise RuntimeError("Gemini receipt staging was not reserved")
        accepted = schedule_receipt(entry, write, observe)
        staged.append(accepted)
        return accepted

    submission = (
        ScheduledUsageReceipt(submit_receipt, schedule)
        if schedule_receipt is not None and submit_receipt is not None
        else submit_receipt
    )

    def bill(body: object) -> None:
        _emit_billing(
            _billing_tokens(body),
            catalog=catalog,
            now=now(),
            submit_receipt=submission,
        )

    try:
        client = httpx.AsyncClient(timeout=timeout_s, transport=transport)
    except httpx.HTTPError as exc:
        # Only a modelled transport failure becomes EmbeddingAPIError;
        # invalid local setup and programming errors retain their identity.
        raise EmbeddingAPIError(f"embed HTTP client init failed: {exc!r}") from exc
    try:
        async with client:

            async def _call() -> object:
                return await post_attempt_once(client, endpoint, timeout_s, headers, payload, bill)

            body = await aretry_jittered(policy, rng=rng, asleep=asleep)(_call)
    except EmbeddingAPIError:
        raise
    except httpx.HTTPError as exc:
        raise EmbeddingAPIError(
            f"Gemini embed failed after {policy.max_attempts} attempts: {exc!r}"
        ) from exc
    for accepted in staged:
        waiting = asyncio.wrap_future(accepted)
        waiting.add_done_callback(_observe_staging)
        await asyncio.shield(waiting)
    return _vectors_from_body(body, texts)


def _observe_staging(result: asyncio.Future[None]) -> None:
    if not result.cancelled():
        _ = result.exception()


class GeminiEmbeddingProvider:
    """`EmbeddingProvider` for Gemini Embedding 2 (text mode).

    Owns the endpoint, payload, auth, per-site network retry policies,
    dim and shape validation. The service
    root supplies the catalog used by accounting. Ledger delivery runs
    independently after the usage receipt is staged.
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
        submit_receipt: UsageReceiptSubmitter | None = None,
        reserve_receipt: ReserveUsageReceipt | None = None,
        timeout_s: float,
        api_key: str | None,
        endpoint: str = ENDPOINT,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], None] = retry_sleep,
        asleep: Callable[[float], Awaitable[None]] = retry_asleep,
        now: Callable[[], datetime],
        rng: random.Random,
    ) -> None:
        self._catalog = catalog
        self._submit_receipt = submit_receipt
        self._reserve_receipt = reserve_receipt
        self._timeout_s = timeout_s
        self._api_key = api_key
        self._endpoint = endpoint
        self._transport = transport
        self._sleep = sleep
        self._asleep = asleep
        self._now = now
        self.rng = rng

    def embed_batch(self, texts: list[str]) -> np.ndarray:
        """Batch embed markdown file contents for indexing. (N, DIM) float32."""
        return embed(
            texts,
            task_type="RETRIEVAL_DOCUMENT",
            catalog=self._catalog,
            submit_receipt=self._submit_receipt,
            timeout_s=self._timeout_s,
            api_key=self._api_key,
            endpoint=self._endpoint,
            transport=self._transport,
            sleep=self._sleep,
            now=self._now,
            rng=self.rng,
        )

    def embed_query(self, text: str) -> np.ndarray:
        """Embed single query for search. (DIM,) float32."""
        embedded = embed(
            [text],
            task_type="RETRIEVAL_QUERY",
            catalog=self._catalog,
            submit_receipt=self._submit_receipt,
            timeout_s=self._timeout_s,
            api_key=self._api_key,
            endpoint=self._endpoint,
            policy=QUERY_EMBED_POLICY,
            transport=self._transport,
            sleep=self._sleep,
            now=self._now,
            rng=self.rng,
        )
        return row_vectors(embedded)[0]

    async def embed_query_async(self, text: str) -> np.ndarray:
        """Async embed of a single query for search. (DIM,) float32."""
        embedded = await embed_async(
            [text],
            task_type="RETRIEVAL_QUERY",
            catalog=self._catalog,
            submit_receipt=self._submit_receipt,
            reserve_receipt=self._reserve_receipt,
            timeout_s=self._timeout_s,
            api_key=self._api_key,
            endpoint=self._endpoint,
            policy=QUERY_EMBED_POLICY,
            transport=self._transport,
            asleep=self._asleep,
            now=self._now,
            rng=self.rng,
        )
        return row_vectors(embedded)[0]
