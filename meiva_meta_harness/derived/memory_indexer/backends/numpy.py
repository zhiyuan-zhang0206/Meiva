"""NumPy memory search backend — HTTP client over the local memory_search service.

The storage lives in the standalone `meiva_meta_harness/derived/memory_search/` process
(loopback HTTP on 19531), so the indexer daemon (write path) and the
gateway (read path) both talk to it over HTTP — one process owns the
in-memory matrix + npz, no cross-process shared state.

`connect()` opens the sync client the daemon's batched writes use and
probes the service (a real GET /meta — the retry loop in
`meiva_meta_harness.derived.memory_indexer.daemon` calls connect() until the service is up).
The gateway's `search_topk_async` opens a per-call async client bounded by
the caller's deadline.
"""

from __future__ import annotations

from collections.abc import Sequence

import httpx
import numpy as np
from pydantic import BaseModel, ConfigDict, TypeAdapter

from base.api_contracts.memory_search import (
    EMBEDDING_SPACE_HEADER,
    INDEX_API_PREFIX,
    KIND_BODY,
    ChunkHit,
)
from base.host.net.auth import bearer_header
from meiva_meta_harness.derived.memory_indexer.backends.base import BATCH_COMMIT_TIMEOUT_S


# meiva:note
# The memory_search service's wire shapes as this client reads them: the `/search` hits and the
# `/meta` rows (path -> mtime, content hash, provider fingerprint).
class _Hit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    path: str
    kind: str
    chunk_idx: int
    score: float
    content_hash: str


class _Hits(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    hits: tuple[_Hit, ...]


_META = TypeAdapter(dict[str, tuple[float, str, str]])


def _hits_of(content: bytes) -> list[ChunkHit]:
    """The `/search` response body as `ChunkHit`s (the service's wire shape)."""
    return [
        ChunkHit(
            path=hit.path,
            kind=hit.kind,
            chunk_idx=hit.chunk_idx,
            score=hit.score,
            content_hash=hit.content_hash,
        )
        for hit in _Hits.model_validate_json(content).hits
    ]


class NumPyBackend:
    """HTTP client for the NumPy memory-search service."""

    def __init__(
        self,
        *,
        uri: str,
        fingerprint: str,
        readonly: bool = False,
        cluster_token: str | None = None,
    ) -> None:
        self._uri = uri
        headers = {EMBEDDING_SPACE_HEADER: fingerprint}
        if cluster_token is not None:
            token = cluster_token.strip()
            if not token:
                raise ValueError("cluster_token must not be empty")
            headers.update(bearer_header(token))
        self._headers = headers
        self._client: httpx.Client | None = None
        self._readonly = readonly

    def connect(self) -> None:
        """Open the sync client + prove the service answers (a real GET
        /meta, not a TCP connect — a foreign process on the port fails here
        and the daemon's retry loop keeps waiting)."""
        client = httpx.Client(base_url=self._uri, timeout=5.0, headers=self._headers)
        try:
            response = client.get(f"{INDEX_API_PREFIX}/meta").raise_for_status()
            _META.validate_json(response.content)
        except Exception:
            client.close()
            raise
        self._client = client

    def close(self) -> None:
        """Close the client when one exists; idempotent."""
        if self._client is not None:
            self._client.close()
            self._client = None

    def _require_client(self) -> httpx.Client:
        if self._client is None:
            raise RuntimeError("memory-search client not connected — call connect() first")
        return self._client

    def _require_writable(self) -> None:
        """Reject mutations through a backend created for read-only work."""
        if self._readonly:
            raise RuntimeError(
                "numpy backend is read-only; only the indexer daemon's cold-start "
                "reconcile on startup may write this index"
            )

    def upsert(
        self,
        path: str,
        mtime: float,
        content_hash: str,
        embedding: np.ndarray,
        *,
        kind: str = KIND_BODY,
        chunk_idx: int = 0,
    ) -> None:
        """Write / update one chunk row — see `backends.base`."""
        self._require_writable()
        resp = self._require_client().post(
            f"{INDEX_API_PREFIX}/upsert",
            json={
                "path": path,
                "mtime": float(mtime),
                "content_hash": content_hash,
                "kind": kind,
                "chunk_idx": int(chunk_idx),
                "vector": embedding.astype(np.float32).tolist(),
            },
        )
        resp.raise_for_status()

    def upsert_many(self, rows: Sequence[tuple[str, float, str, np.ndarray, str, int]]) -> None:
        """Write chunk rows in one service request and one npz save."""
        self._require_writable()
        if not rows:
            return
        resp = self._require_client().post(
            f"{INDEX_API_PREFIX}/upsert_batch",
            json={
                "rows": [
                    {
                        "path": path,
                        "mtime": float(mtime),
                        "content_hash": content_hash,
                        "kind": kind,
                        "chunk_idx": int(chunk_idx),
                        "vector": embedding.astype(np.float32).tolist(),
                    }
                    for path, mtime, content_hash, embedding, kind, chunk_idx in rows
                ]
            },
            timeout=BATCH_COMMIT_TIMEOUT_S,
        )
        resp.raise_for_status()

    def delete(self, path: str) -> None:
        """Delete every chunk row of `path`; the service no-ops when absent."""
        self._require_writable()
        self._require_client().post(
            f"{INDEX_API_PREFIX}/delete", json={"path": path}
        ).raise_for_status()

    def delete_stale_rows(
        self,
        entries: Sequence[tuple[str, dict[str, int]]],
    ) -> None:
        """Tail-cleanup — one HTTP call + one npz save for the
        whole batch. Each kind keeps only rows with indices below its limit."""
        self._require_writable()
        if not entries:
            return
        self._require_client().post(
            f"{INDEX_API_PREFIX}/delete_stale_batch",
            json={"entries": [{"path": path, "kind_limits": limits} for path, limits in entries]},
        ).raise_for_status()

    def all_meta(self) -> dict[str, tuple[float, str, str]]:
        """Per-path (mtime, content_hash, provider_fingerprint) — see
        `backends.base`."""
        resp = self._require_client().get(f"{INDEX_API_PREFIX}/meta")
        resp.raise_for_status()
        return _META.validate_json(resp.content)

    def search_topk(
        self, query_vector: np.ndarray, k: int, *, chunks_per_path: int = 1
    ) -> list[ChunkHit]:
        """Exact cosine top-k files, up to `chunks_per_path` best chunks each — see `backends.base`."""
        payload: dict[str, object] = {
            "vector": query_vector.astype(np.float32).tolist(),
            "k": k,
        }
        if chunks_per_path != 1:
            payload["chunks_per_path"] = chunks_per_path
        resp = self._require_client().post(f"{INDEX_API_PREFIX}/search", json=payload)
        resp.raise_for_status()
        return _hits_of(resp.content)

    async def search_topk_async(
        self, query_vector: np.ndarray, k: int, *, timeout: float, chunks_per_path: int = 1
    ) -> list[ChunkHit]:
        """Async twin of `search_topk` — a per-call async client bounded by
        the caller's deadline, closed in `finally`."""
        payload: dict[str, object] = {
            "vector": query_vector.astype(np.float32).tolist(),
            "k": k,
        }
        if chunks_per_path != 1:
            payload["chunks_per_path"] = chunks_per_path
        async with httpx.AsyncClient(
            base_url=self._uri, timeout=timeout, headers=self._headers
        ) as client:
            resp = await client.post(f"{INDEX_API_PREFIX}/search", json=payload)
            resp.raise_for_status()
            return _hits_of(resp.content)
