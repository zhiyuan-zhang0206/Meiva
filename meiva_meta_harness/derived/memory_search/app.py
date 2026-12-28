"""Exact-search HTTP service for the memory pool (vector store + single-hop query endpoint).

The single-process owner of the in-memory matrix and its `vectors.npz`
persistence file. Every mutation writes the full archive to a temp file and
atomically renames it over the target before responding, so a kill
-after-ack never loses a row.

`GET /stats` reports current chunk rows plus the duration of the most recent
npz save. A lifespan background task samples the same two numbers every 60s
and emits them as a `memory_search_stats` local log event.

When configured as a fleet-level shared service (`cluster_token` set), all
`/v1/*` and `/stats` routes require `Authorization: Bearer <meiva.token>`
(HTTP 401 on missing/invalid). Write endpoints (`/v1/upsert*`, `/v1/delete*`)
are always restricted to loopback clients (HTTP 403 otherwise); non-loopback
listeners also bind `127.0.0.1` on the same port so the local `memory-indexer`
can write over loopback while remote peers can only read.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from ipaddress import ip_address
from typing import Annotated, Protocol

import numpy as np
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, FiniteFloat, TypeAdapter, ValidationError

from base import telemetry
from base.api_contracts.memory_search import (
    EMBEDDING_SPACE_HEADER,
    EXCLUDED_MEMORY_BASENAMES,
    INDEX_API_PREFIX,
    MEMORY_SEARCH_MAX_CHUNKS_PER_PATH,
    MEMORY_SEARCH_MAX_K,
    MemoryContextBlock,
    MemorySearchPurpose,
    RelativeMemoryPath,
    RerankCandidate,
    RerankHit,
    RerankRequest,
    RerankResponse,
    TextSearchRequest,
)
from base.embeddings.vectors import EmbeddingAPIError
from base.host.net.auth import verify_bearer
from meiva_meta_harness.derived.memory_search.rerank import DecisionRerankError
from meiva_meta_harness.derived.memory_search.store import MemoryStore

_log = logging.getLogger("meiva_meta_harness.derived.memory_search.app")

MAX_K = MEMORY_SEARCH_MAX_K
MAX_CHUNKS_PER_PATH = MEMORY_SEARCH_MAX_CHUNKS_PER_PATH

_STATS_FLUSH_INTERVAL_S = 60.0


class QueryEmbedder(Protocol):
    async def embed_query_async(self, text: str) -> np.ndarray: ...


class DecisionReranker(Protocol):
    async def rerank(
        self,
        query: str,
        candidates: Sequence[RerankCandidate],
        *,
        context_blocks: Sequence[MemoryContextBlock] = (),
        purpose: MemorySearchPurpose = "search",
    ) -> list[RerankHit]: ...


class _Refusal(BaseModel):
    loc: tuple[str | int, ...]
    msg: str
    type: str


_REFUSALS = TypeAdapter(list[_Refusal])


class DeleteBody(BaseModel):
    path: RelativeMemoryPath


class DeleteStaleRow(BaseModel):
    path: RelativeMemoryPath
    kind_limits: dict[str, int]


class DeleteStaleBatchBody(BaseModel):
    entries: list[DeleteStaleRow] = Field(min_length=1)


def _require_loopback(request: Request) -> None:
    client = request.client
    if client is None:
        raise HTTPException(status_code=403, detail="write endpoints require a loopback client")
    try:
        address = ip_address(client.host)
    except ValueError as exc:
        raise HTTPException(
            status_code=403, detail="write endpoints require a loopback client"
        ) from exc
    effective = (
        address.ipv4_mapped if address.version == 6 and address.ipv4_mapped is not None else address
    )
    if not effective.is_loopback:
        raise HTTPException(status_code=403, detail="write endpoints require a loopback client")


def emit_memory_search_stats(rows: int, last_save_seconds: float | None) -> None:
    """Emit one `memory_search_stats` telemetry event carrying the store's absolute state."""
    attributes: dict[str, int | float] = {"rows": rows}
    if last_save_seconds is not None:
        attributes["last_save_seconds"] = last_save_seconds
    telemetry.emit("telemetry", "memory_search_stats", attributes=attributes)


async def _stats_flusher(store: MemoryStore) -> None:
    """Emit periodic stats from a single committed snapshot."""
    while True:
        await asyncio.sleep(_STATS_FLUSH_INTERVAL_S)
        try:
            emit_memory_search_stats(*store.stats())
        except Exception:
            _log.warning("[memory_search] stats emit failed", exc_info=True)


def _mount_mutations(
    app: APIRouter, store: MemoryStore, max_batch_rows: int, embedding_dim: int
) -> None:
    """Mount the four loopback-only protocol write endpoints on `app`."""
    writer_admission = asyncio.Lock()

    class UpsertBody(BaseModel):
        path: RelativeMemoryPath
        mtime: FiniteFloat
        content_hash: str
        kind: str
        chunk_idx: int
        vector: list[float] = Field(max_length=embedding_dim)

    class UpsertBatchBody(BaseModel):
        rows: list[UpsertBody] = Field(min_length=1)

    def check_batch(size: int) -> None:
        if size > max_batch_rows:
            raise HTTPException(
                status_code=422, detail=f"batch of {size} rows exceeds the limit {max_batch_rows}"
            )

    def upsert_rows(rows: list[UpsertBody]) -> None:
        store.upsert_many(
            [
                (
                    row.path,
                    row.mtime,
                    row.content_hash,
                    np.asarray(row.vector, dtype=np.float32),
                    row.kind,
                    row.chunk_idx,
                )
                for row in rows
            ]
        )

    async def commit_upserts(rows: list[UpsertBody]) -> dict[str, str]:
        try:
            async with writer_admission:
                await asyncio.to_thread(upsert_rows, rows)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"status": "ok"}

    @app.post("/upsert", dependencies=[Depends(_require_loopback)])
    async def upsert(body: UpsertBody) -> dict[str, str]:
        return await commit_upserts([body])

    @app.post("/upsert_batch", dependencies=[Depends(_require_loopback)])
    async def upsert_batch(body: UpsertBatchBody) -> dict[str, str]:
        check_batch(len(body.rows))
        return await commit_upserts(body.rows)

    @app.post("/delete", dependencies=[Depends(_require_loopback)])
    async def delete(body: DeleteBody) -> dict[str, str]:
        async with writer_admission:
            await asyncio.to_thread(store.delete, body.path)
        return {"status": "ok"}

    @app.post("/delete_stale_batch", dependencies=[Depends(_require_loopback)])
    async def delete_stale_batch(body: DeleteStaleBatchBody) -> dict[str, str]:
        """Persist tail cleanup for all supplied paths in one npz save."""
        check_batch(len(body.entries))
        async with writer_admission:
            await asyncio.to_thread(
                store.delete_stale_rows, [(row.path, row.kind_limits) for row in body.entries]
            )
        return {"status": "ok"}


async def _parse_strict_body[M: BaseModel](request: Request, model: type[M]) -> M:
    raw = await request.body()
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        detail = [
            {"loc": list(err["loc"]), "msg": err["msg"], "type": err["type"]}
            for err in exc.errors(include_input=False)
        ]
        raise HTTPException(status_code=422, detail=detail) from exc


def _mount_queries(
    protocol: APIRouter,
    text_search: APIRouter,
    store: MemoryStore,
    embedding_dim: int,
    query_embedder: QueryEmbedder | None,
    decision_reranker: DecisionReranker | None,
) -> None:
    """Mount `/v1/meta`, `/v1/search`, Stage-1 `/v1/search_text`, and Stage-2 `/v1/rerank`."""

    class SearchBody(BaseModel):
        vector: list[float] = Field(max_length=embedding_dim)
        k: int = Field(ge=1, le=MAX_K)
        chunks_per_path: int = Field(default=1, ge=1, le=MAX_CHUNKS_PER_PATH)

    @protocol.get("/meta")
    def meta() -> dict[str, tuple[float, str, str]]:
        """Per-path (mtime, content_hash, provider_fingerprint) — the reconcile key."""
        return store.all_meta()

    @protocol.post("/search")
    def search(body: SearchBody) -> dict[str, list[dict[str, str | int | float]]]:
        vector = np.asarray(body.vector, dtype=np.float32)
        try:
            hits = store.search_topk(vector, body.k, chunks_per_path=body.chunks_per_path)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"hits": [hit._asdict() for hit in hits]}

    @text_search.post("/search_text")
    async def search_text(
        request: Request,
    ) -> dict[str, str | list[dict[str, str | int | float]]]:
        body = await _parse_strict_body(request, TextSearchRequest)
        if query_embedder is None:
            raise HTTPException(
                status_code=503,
                detail="query embedder is not configured on this memory-search server",
            )
        try:
            vector = await query_embedder.embed_query_async(body.query)
        except EmbeddingAPIError as exc:
            _log.warning("[memory_search] query embedding failed: %s", exc)
            raise HTTPException(status_code=503, detail=f"query embedding failed: {exc}") from exc
        try:
            hits = store.search_topk(
                vector,
                body.k,
                chunks_per_path=body.chunks_per_path,
                exclude=body.exclude,
                excluded_basenames=EXCLUDED_MEMORY_BASENAMES,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "hits": [hit._asdict() for hit in hits],
            "embedding_space": store.fingerprint,
        }

    @text_search.post("/rerank")
    async def rerank(request: Request) -> RerankResponse:
        body = await _parse_strict_body(request, RerankRequest)
        if decision_reranker is None:
            raise HTTPException(
                status_code=503,
                detail="decision reranker is not configured on this memory-search server",
            )
        try:
            hits = await decision_reranker.rerank(
                body.query,
                body.candidates,
                context_blocks=body.context_blocks,
                purpose=body.purpose,
            )
        except DecisionRerankError as exc:
            _log.warning("[memory_search] decision rerank failed: %s", exc)
            raise HTTPException(status_code=503, detail=f"decision rerank failed: {exc}") from exc
        return RerankResponse(hits=tuple(hits))


def build_app(
    store: MemoryStore,
    max_batch_rows: int,
    *,
    embedding_dim: int,
    cluster_token: str | None = None,
    query_embedder: QueryEmbedder | None = None,
    decision_reranker: DecisionReranker | None = None,
) -> FastAPI:
    """Serve committed snapshots while writers build and persist the next one."""

    def require_cluster_auth(authorization: Annotated[str | None, Header()] = None) -> None:
        if cluster_token is None:
            return
        if not verify_bearer(authorization, cluster_token):
            raise HTTPException(status_code=401, detail="missing or invalid bearer token")

    async def require_space(request: Request) -> None:
        try:
            store.require_space(request.headers.get(EMBEDDING_SPACE_HEADER))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    async def check_optional_space(request: Request) -> None:
        header = request.headers.get(EMBEDDING_SPACE_HEADER)
        if header is None:
            return
        try:
            store.require_space(header)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        async with asyncio.TaskGroup() as background:
            flusher = background.create_task(_stats_flusher(store))
            try:
                yield
            finally:
                _ = flusher.cancel()

    app = FastAPI(title="meiva-memory-search", lifespan=lifespan)

    @app.exception_handler(RequestValidationError)
    async def refuse_body(_request: Request, exc: RequestValidationError) -> JSONResponse:
        """Refuse without echoing the input: a NaN or a lone surrogate in it cannot be sent back."""
        errors = _REFUSALS.validate_python(exc.errors())
        return JSONResponse({"detail": [error.model_dump() for error in errors]}, status_code=422)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/stats", dependencies=[Depends(require_cluster_auth)])
    async def stats() -> dict[str, int | float | None]:
        rows, elapsed = store.stats()
        return {"rows": rows, "last_save_seconds": elapsed}

    protocol = APIRouter(
        prefix=INDEX_API_PREFIX,
        dependencies=[Depends(require_cluster_auth), Depends(require_space)],
    )
    text_search = APIRouter(
        prefix=INDEX_API_PREFIX,
        dependencies=[Depends(require_cluster_auth), Depends(check_optional_space)],
    )
    _mount_mutations(protocol, store, max_batch_rows, embedding_dim)
    _mount_queries(protocol, text_search, store, embedding_dim, query_embedder, decision_reranker)
    app.include_router(protocol)
    app.include_router(text_search)
    return app
