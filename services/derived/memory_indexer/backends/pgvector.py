"""PGVector-backed memory search backend — the cluster Postgres as vector store.

Storage: a `memory_embeddings` table in the cluster's own Postgres (the same
database every other gateway table lives in), schema aligned with the chunk
rows the numpy store keeps:

- `pk` VARCHAR(2048) PK — the same folded `{path}\x1f{kind}\x1f{chunk_idx}`
  key (`base.pk_of`), so reconciliation tooling can compare rows across
  backends 1:1
- `path` VARCHAR(1024), `kind` VARCHAR(16), `chunk_idx` BIGINT,
  `mtime` DOUBLE PRECISION, `content_hash` VARCHAR(128)
- `embedder` VARCHAR(64) — the embedding provider `fingerprint` the row
  was produced with (semantic-space id; a change re-embeds the row)
- `vector` vector(dim) — pgvector; dim = the provider's width, injected by
  the factory and checked at connect (the indexer daemon rebuilds a mismatch)

The table is a **derived cache** (rebuildable from the memory pool by the
indexer daemon's cold-start reconcile), exactly like the numpy store.
Its DDL is not a migration (migrations govern business data and must apply
without pgvector) and not a runtime effect either: the gateway's `meiva start`
creates or rebuilds it through `prepare_table`, acting as the schema owner,
and every runtime `connect()` only validates it. It requires the pgvector
binary in the cluster's Postgres — provisioned by
`scripts/provision/database.sh` and CI's `install-pg-redis` action.

Search is exact: `vector <=> %s::vector` over every row (a few thousand rows
x 3072 dims is single-digit ms), aggregated per path (minimum distance wins)
and returned as top-k paths. Its native cosine distance is 1 - similarity.
No approximate index yet: at the current pool size an exact scan is cheaper
than an HNSW build.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

import numpy as np
import psycopg
from psycopg import sql as pgsql
from psycopg.rows import class_row
from psycopg_pool import ConnectionPool

from base.db import Database
from base.db.transaction import write_transaction
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_of
from services.derived.memory_indexer.backends.base import KIND_BODY, ChunkHit, pk_of

_log = logging.getLogger("services.derived.memory_indexer.backends.pgvector")

EMBEDDINGS_TABLE = "memory_embeddings"

# The table name is a module constant and appears verbatim in every
# statement (a plain LiteralString satisfies psycopg's execute typing); only
# the vector dim is runtime data (the provider's width), composed with
# psycopg.sql. The table is a derived cache — width mismatch or a missing
# column (a pre-provider-era table) drops + recreates, see `prepare_table`.
_CREATE_TABLE_SQL = pgsql.SQL(
    """
CREATE TABLE IF NOT EXISTS memory_embeddings (
    pk           VARCHAR(2048) PRIMARY KEY,
    path         VARCHAR(1024) NOT NULL,
    kind         VARCHAR(16) NOT NULL,
    chunk_idx    BIGINT NOT NULL,
    mtime        DOUBLE PRECISION NOT NULL,
    content_hash VARCHAR(128) NOT NULL,
    embedder     VARCHAR(64) NOT NULL,
    vector       vector({dim}) NOT NULL
)
"""
)


def _create_table_sql(dim: int) -> pgsql.Composed:
    """The CREATE TABLE statement at the provider's `dim`."""
    return _CREATE_TABLE_SQL.format(dim=pgsql.Literal(dim))


_UPSERT_SQL = """
INSERT INTO memory_embeddings (pk, path, kind, chunk_idx, mtime, content_hash, embedder, vector)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)
ON CONFLICT (pk) DO UPDATE SET
    path = EXCLUDED.path,
    kind = EXCLUDED.kind,
    chunk_idx = EXCLUDED.chunk_idx,
    mtime = EXCLUDED.mtime,
    content_hash = EXCLUDED.content_hash,
    embedder = EXCLUDED.embedder,
    vector = EXCLUDED.vector
"""

_DELETE_SQL = "DELETE FROM memory_embeddings WHERE path = %s"

# The indexer writes contiguous chunk_idx from 0 per kind, so rows whose kind
# is absent from the current file (limit 0) or past its last index are tails.
_DELETE_STALE_SQL = (
    "DELETE FROM memory_embeddings WHERE path = %s AND ("
    "  (kind = 'desc' AND chunk_idx >= %s) OR"
    "  (kind = 'body' AND chunk_idx >= %s))"
)

_ALL_META_SQL = "SELECT path, mtime, content_hash, embedder FROM memory_embeddings"

_SEARCH_SQL = """
WITH scored AS (
    SELECT path, kind, chunk_idx, (vector <=> %s::vector) AS distance
    FROM memory_embeddings
    WHERE embedder = %s
),
per_path AS (
    SELECT
        path,
        kind,
        chunk_idx,
        distance,
        ROW_NUMBER() OVER (
            PARTITION BY path
            ORDER BY distance ASC, kind ASC, chunk_idx ASC
        ) AS chunk_rank
    FROM scored
),
top_paths AS (
    SELECT path
    FROM per_path
    WHERE chunk_rank = 1
    ORDER BY distance ASC, path ASC
    LIMIT %s
)
SELECT p.path, p.kind, p.chunk_idx, p.distance
FROM per_path p
JOIN top_paths t ON p.path = t.path
WHERE p.chunk_rank <= %s
ORDER BY p.distance ASC, p.path ASC, p.chunk_rank ASC
"""


@dataclass(frozen=True)
class _MetaRow:
    path: str
    mtime: float
    content_hash: str
    embedder: str


@dataclass(frozen=True)
class _HitRow:
    path: str
    kind: str
    chunk_idx: int
    distance: float | None


@dataclass(frozen=True)
class _TypmodRow:
    atttypmod: int | None


def _floats(embedding: np.ndarray) -> list[float]:
    # meiva:note
    # ndarray iteration and tolist() are typed Any; a one-dimensional float32
    # vector converts to Python floats, and any other input (a scalar, a matrix) is refused with
    # TypeError, whether it comes from the indexer or from a query vector.
    values = object_of(embedding.astype(np.float32).tolist)
    if not is_object_list(values):
        raise TypeError("embedding must be a one-dimensional vector")
    floats: list[float] = []
    for value in values:
        if not isinstance(value, float):
            raise TypeError("embedding must be a one-dimensional vector")
        floats.append(value)
    return floats


def _vector_text(embedding: np.ndarray) -> str:
    """The pgvector literal for a float32 vector — `[v0, v1, ...]`.

    Passed as a bound parameter cast with `::vector`, so the string never
    touches SQL text (no injection surface) and no client-side vector adapter
    dependency is needed.
    """
    return "[" + ",".join(str(v) for v in _floats(embedding)) + "]"


def _upsert_params(
    path: str,
    mtime: float,
    content_hash: str,
    embedding: np.ndarray,
    kind: str,
    chunk_idx: int,
    fingerprint: str,
) -> tuple[object, ...]:
    """Bound parameters shared by the single and batch write paths."""
    return (
        pk_of(path, kind, chunk_idx),
        path,
        kind,
        int(chunk_idx),
        float(mtime),
        content_hash,
        fingerprint,
        _vector_text(embedding),
    )


def _dim_of(client: psycopg.Connection) -> int | None:
    """The `vector(N)` typmod dim of the table's vector column, or None when
    the table does not exist.

    pgvector encodes the dim as the typmod itself (verified against real
    vector(3072) / vector(768) columns: atttypmod == dim)."""
    row = (
        client.cursor(row_factory=class_row(_TypmodRow))
        .execute(
            "SELECT atttypmod FROM pg_attribute "
            "WHERE attrelid = to_regclass(%s) AND attname = 'vector'",
            (EMBEDDINGS_TABLE,),
        )
        .fetchone()
    )
    return None if row is None else row.atttypmod


_EXPECTED_COLUMNS = {
    "pk",
    "path",
    "kind",
    "chunk_idx",
    "mtime",
    "content_hash",
    "embedder",
    "vector",
}


def _columns_of(client: psycopg.Connection) -> set[str]:
    """The table's live column set, or empty when the table does not exist."""
    rows = client.execute(
        "SELECT attname FROM pg_attribute "
        "WHERE attrelid = to_regclass(%s) AND attnum > 0 AND NOT attisdropped",
        (EMBEDDINGS_TABLE,),
    ).fetchall()
    return {r[0] for r in rows}


def _schema_problem(client: psycopg.Connection, dim: int) -> str | None:
    """Describe why the table cannot serve vectors at `dim`, if anything."""
    table_dim = _dim_of(client)
    columns = _columns_of(client)
    if not columns:
        return "is missing"
    if table_dim is None:
        return "is missing its vector column"
    if table_dim != dim:
        return f"has vector dimension {table_dim}, expected {dim}"
    if columns != _EXPECTED_COLUMNS:
        missing = sorted(_EXPECTED_COLUMNS - columns)
        extra = sorted(columns - _EXPECTED_COLUMNS)
        details: list[str] = []
        if missing:
            details.append(f"missing columns {missing}")
        if extra:
            details.append(f"unexpected columns {extra}")
        return "has a column mismatch (" + "; ".join(details) + ")"
    return None


def validate_schema(client: psycopg.Connection, dim: int) -> None:
    """Validate the derived-cache table; runtime connections never create,
    drop or rebuild it (`prepare_table` at start is its only writer)."""
    problem = _schema_problem(client, dim)
    if problem is not None:
        raise RuntimeError(
            f"pgvector table {EMBEDDINGS_TABLE!r} {problem}; runtime connections never create or "
            "rebuild it. Run `meiva start --all-services` (or this unit's own service selection) on the gateway: it prepares the table for the "
            "configured embedding dimension."
        )


def prepare_table(client: psycopg.Connection, dim: int) -> None:
    """Create the derived-cache table at `dim`, rebuilding a stale one.

    Called by the gateway's start preparation on a connection acting as the
    schema owner, so the table stays owner-owned. A table with another width or
    column set is dropped and recreated empty; the indexer daemon's cold-start
    reconcile then re-embeds the pool. A database without the pgvector
    extension (binaries absent) is left alone: the indexer's startup preflight
    owns that failure and names the fix.
    """
    if client.execute("SELECT 1 FROM pg_extension WHERE extname = 'vector'").fetchone() is None:
        _log.warning("[pgvector] extension absent; %s not prepared", EMBEDDINGS_TABLE)
        return
    problem = _schema_problem(client, dim)
    if problem is None:
        return
    if problem != "is missing":
        _log.warning(
            "[pgvector] table %s %s — dropping + recreating; the indexer daemon "
            "cold-start reconcile will rebuild the index",
            EMBEDDINGS_TABLE,
            problem,
        )
        client.execute("DROP TABLE memory_embeddings")
    client.execute(_create_table_sql(dim))
    client.commit()


class PGVectorBackend:
    """Protocol-compliant backend over the cluster Postgres + pgvector.

    The vector space is injected (factory wiring): `dim` is the table's
    vector width and `fingerprint` is stamped on every row — no import of
    provider constants. `connect()` opens a long-lived connection pool and
    validates the schema — the indexer daemon's path. The gateway's read path
    never calls `connect()`; each `search_topk_async` opens one short-lived
    connection instead (bounded by the caller's deadline, no pool lifecycle
    to leak).
    """

    name = "pgvector"

    def __init__(
        self, database: Database, dim: int, fingerprint: str, *, readonly: bool = False
    ) -> None:
        self._database = database
        self._dim = dim
        self._fingerprint = fingerprint
        self._pool: ConnectionPool | None = None
        self._readonly = readonly

    @contextmanager
    def _conn(self, *, timeout: float | None = None) -> Generator[psycopg.Connection, None, None]:
        """A connection to run one operation on: a pool borrow when connected,
        a short-lived dial otherwise. Both arms commit on success; a failing
        block rolls back (pool reset / close)."""
        if self._pool is not None:
            with self._pool.connection(timeout=timeout) as conn:
                yield conn
                conn.commit()
        else:
            with self._database.connect() as conn:
                yield conn
                conn.commit()

    @contextmanager
    def _write_conn(
        self, *, timeout: float | None = None
    ) -> Generator[psycopg.Connection, None, None]:
        """A connection whose transaction declares write intent before DML."""
        if self._pool is None:
            with self._database.write_transaction() as conn:
                yield conn
        else:
            with write_transaction(self._pool, timeout=timeout) as conn:
                yield conn

    def connect(self) -> None:
        """Open the connection pool + validate the table at this dim.

        The pool exists so the indexer daemon's batched upserts do not pay a
        dial per batch; `Database.pool()` is the only sanctioned pool
        constructor (keepalives + statement ceiling)."""
        self._pool = self._database.pool()
        try:
            with self._pool.connection() as conn:
                validate_schema(conn, self._dim)
        except Exception:
            self.close()
            raise

    def _require_writable(self) -> None:
        """Reject mutations through a backend created for read-only work."""
        if self._readonly:
            raise RuntimeError(
                "pgvector backend is read-only; only the indexer daemon's cold-start "
                "reconcile on startup may write this table"
            )

    def close(self) -> None:
        """Close the pool when one exists; idempotent."""
        if self._pool is not None:
            self._pool.close()
            self._pool = None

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
        """Write / update one chunk row, keyed by (path, kind, chunk_idx).

        Re-upserting the same triple overwrites in place via the folded pk —
        the same semantics as the numpy store."""
        self._require_writable()
        with self._write_conn() as conn:
            conn.execute(
                _UPSERT_SQL,
                _upsert_params(
                    path,
                    mtime,
                    content_hash,
                    embedding,
                    kind,
                    chunk_idx,
                    self._fingerprint,
                ),
            )

    def upsert_many(self, rows: Sequence[tuple[str, float, str, np.ndarray, str, int]]) -> None:
        """Write chunk rows through one transaction and one executemany."""
        self._require_writable()
        if not rows:
            return
        params = [
            _upsert_params(path, mtime, hash_, embedding, kind, chunk_idx, self._fingerprint)
            for path, mtime, hash_, embedding, kind, chunk_idx in rows
        ]
        with self._write_conn() as conn, conn.cursor() as cursor:
            cursor.executemany(_UPSERT_SQL, params)

    def delete(self, path: str) -> None:
        """Delete every chunk row of `path`. No-ops when the path has no rows.

        Plain equality — no filter-expression escaping."""
        self._require_writable()
        with self._write_conn() as conn:
            conn.execute(_DELETE_SQL, (path,))

    def delete_stale_rows(
        self,
        entries: Sequence[tuple[str, dict[str, int]]],
    ) -> None:
        """Tail-cleanup (issue #1946) — see the backend protocol. The whole
        batch runs in one transaction."""
        self._require_writable()
        if not entries:
            return
        with self._write_conn() as conn:
            for path, kind_limits in entries:
                conn.execute(
                    _DELETE_STALE_SQL,
                    (path, kind_limits.get("desc", 0), kind_limits.get("body", 0)),
                )

    def all_meta(self) -> dict[str, tuple[float, str, str]]:
        """Per-path (mtime, content_hash, provider_fingerprint) — one entry
        per **file**, not per chunk (aggregation keeps the max mtime). The fingerprint is the reconcile key's third
        element.

        No row cap."""
        meta: dict[str, tuple[float, str, str]] = {}
        with self._conn() as conn:
            rows = conn.cursor(row_factory=class_row(_MetaRow)).execute(_ALL_META_SQL).fetchall()
        for row in rows:
            prev = meta.get(row.path)
            if prev is None or row.mtime > prev[0]:
                meta[row.path] = (row.mtime, row.content_hash, row.embedder)
        return meta

    def search_topk(
        self, query_vector: np.ndarray, k: int, *, chunks_per_path: int = 1
    ) -> list[ChunkHit]:
        """Cosine top-k files, up to `chunks_per_path` best chunks each — see
        `_search_topk`."""
        return self._search_topk(query_vector, k, None, chunks_per_path=chunks_per_path)

    def _search_topk(
        self,
        query_vector: np.ndarray,
        k: int,
        timeout: float | None,
        *,
        chunks_per_path: int = 1,
    ) -> list[ChunkHit]:
        """Cosine top-k **files**, up to `chunks_per_path` best chunks each.

        `vector <=> %s` is pgvector's cosine distance (1 - cosine_similarity,
        ascending). Exact top-k paths are chosen by minimum chunk distance, up
        to `chunks_per_path` chunks per path are kept, and all returned chunks
        are ordered by cosine similarity `1 - distance` descending; fewer than k
        files when the table has fewer distinct paths; empty when empty.
        `timeout` bounds the pool-borrow wait when connected (None = the pool's
        default)."""
        if chunks_per_path < 1:
            raise ValueError(f"chunks_per_path must be >= 1, got {chunks_per_path}")
        with self._conn(timeout=timeout) as conn:
            rows = (
                conn.cursor(row_factory=class_row(_HitRow))
                .execute(
                    _SEARCH_SQL,
                    (_vector_text(query_vector), self._fingerprint, k, chunks_per_path),
                )
                .fetchall()
            )
        results: list[ChunkHit] = []
        for hit in rows:
            if hit.distance is None:
                # Defensive branch, unreachable against current pgvector
                # (verified on 0.8.6: a zero query vector is defined —
                # similarity fixed at 0, distance 1.0 for every row — and NaN
                # is rejected by Postgres itself with DataException before
                # any row is scored). Kept so a future NULL distance can never
                # become `float(None)` -> TypeError -> 503: an unrankable row
                # is skipped, not ranked and not crashed on.
                continue
            # A zero query vector yields a NaN distance; it has no direction, so every
            # row is equally (un)similar — score 0 rather than a NaN that no ranking holds.
            row_distance = 1.0 if math.isnan(hit.distance) else hit.distance
            results.append(ChunkHit(hit.path, hit.kind, hit.chunk_idx, 1.0 - row_distance))
        return results

    async def search_topk_async(
        self, query_vector: np.ndarray, k: int, *, timeout: float, chunks_per_path: int = 1
    ) -> list[ChunkHit]:
        """Async twin of `search_topk` — thread-pooled over the sync query
        (the protocol allows it; psycopg is sync here). `timeout` bounds the
        pool-borrow wait when connected; the caller's `asyncio.timeout` covers
        the whole call either way."""
        return await asyncio.to_thread(
            self._search_topk, query_vector, k, timeout, chunks_per_path=chunks_per_path
        )
