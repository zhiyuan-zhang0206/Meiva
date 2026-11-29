from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

import ormsgpack
from psycopg import Connection

from base.agents.history.checkpoint_serde import (
    READER_CHECKPOINT_MSGPACK_TYPES,
    RETIRED_CHECKPOINT_MSGPACK_TYPES,
    STATIC_CHECKPOINT_MSGPACK_TYPES,
    RetiredCheckpointType,
    checkpoint_type_status,
    observed_checkpoint_types,
)
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.cluster.dataplane.pg_throwaway_base import format_bytes
from base.db.rows import query_all, query_one

CENSUS_THREADS = 200
_SAMPLE_MESSAGE_THREADS_LIMIT = 50
_SAMPLE_AGENT_FALLBACK_WINDOW = 200

_CENSUS_THREADS_FROM_META = """
WITH ordered_agents AS MATERIALIZED (
    SELECT id
    FROM agents_meta
    ORDER BY last_active_at DESC NULLS LAST, id DESC
)
SELECT a.id::text AS thread_id
FROM ordered_agents a
JOIN LATERAL (
    SELECT 1
    FROM checkpoints c
    WHERE c.thread_id = a.id::text
      AND c.checkpoint_ns = ''
    ORDER BY c.checkpoint_id DESC
    LIMIT 1
) latest ON TRUE
LIMIT %s
"""

_CENSUS_THREADS_FROM_AGENTS = """
WITH ordered_agents AS MATERIALIZED (
    SELECT id
    FROM agents
    ORDER BY id DESC
)
SELECT a.id::text AS thread_id
FROM ordered_agents a
JOIN LATERAL (
    SELECT 1
    FROM checkpoints c
    WHERE c.thread_id = a.id::text
      AND c.checkpoint_ns = ''
    ORDER BY c.checkpoint_id DESC
    LIMIT 1
) latest ON TRUE
LIMIT %s
"""

_CENSUS_THREADS_FROM_CHECKPOINTS = """
WITH RECURSIVE distinct_threads(thread_id) AS (
    (
        SELECT thread_id
        FROM checkpoints
        ORDER BY thread_id DESC
        LIMIT 1
    )
    UNION ALL
    SELECT next_t.thread_id
    FROM distinct_threads dt
    CROSS JOIN LATERAL (
        SELECT c.thread_id
        FROM checkpoints c
        WHERE c.thread_id < dt.thread_id
        ORDER BY c.thread_id DESC
        LIMIT 1
    ) next_t
)
SELECT dt.thread_id
FROM distinct_threads dt
JOIN LATERAL (
    SELECT 1
    FROM checkpoints c
    WHERE c.thread_id = dt.thread_id
      AND c.checkpoint_ns = ''
    ORDER BY c.checkpoint_id DESC
    LIMIT 1
) latest ON TRUE
LIMIT %s
"""

_CENSUS_LATEST_CHECKPOINT = """
WITH latest AS (
    SELECT checkpoint_id,
           (checkpoint->>'ts')::timestamptz AS ts,
           checkpoint->'channel_versions' AS versions
    FROM checkpoints
    WHERE thread_id = %s AND checkpoint_ns = ''
    ORDER BY checkpoint_id DESC
    LIMIT 1
)
SELECT latest.checkpoint_id, latest.ts, channels.key, channels.value
FROM latest
LEFT JOIN LATERAL jsonb_each_text(latest.versions) AS channels ON TRUE
"""

_CENSUS_BLOBS = """
SELECT b.channel, b.version, b.type AS blob_type, b.blob
FROM unnest(%s::text[], %s::text[]) AS wanted(channel, version)
JOIN checkpoint_blobs b
  ON b.thread_id = %s
 AND b.checkpoint_ns = %s
 AND b.channel = wanted.channel
 AND b.version = wanted.version
"""

_CENSUS_WRITES = """
SELECT channel, type AS blob_type, blob
FROM checkpoint_writes
WHERE thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s
"""

_SAMPLE_MESSAGE_THREADS_FROM_META = """
WITH ordered_agents AS MATERIALIZED (
    SELECT id
    FROM agents_meta
    ORDER BY (harness = 'meiva') DESC,
             last_active_at DESC NULLS LAST,
             id DESC
)
SELECT a.id::text AS thread_id
FROM ordered_agents a
JOIN LATERAL (
    SELECT c.checkpoint->'channel_versions' ? 'messages' AS has_messages
    FROM checkpoints c
    WHERE c.thread_id = a.id::text
      AND c.checkpoint_ns = ''
    ORDER BY c.checkpoint_id DESC
    LIMIT 1
) latest ON TRUE
WHERE latest.has_messages
LIMIT %s
"""

_SAMPLE_MESSAGE_THREADS_FROM_AGENTS = """
WITH recent_agents AS MATERIALIZED (
    SELECT id
    FROM agents
    ORDER BY id DESC
    LIMIT %s
)
SELECT a.id::text AS thread_id
FROM recent_agents a
JOIN LATERAL (
    SELECT (c.checkpoint->>'ts')::timestamptz AS ts,
           c.checkpoint->'channel_versions' ? 'messages' AS has_messages
    FROM checkpoints c
    WHERE c.thread_id = a.id::text
      AND c.checkpoint_ns = ''
    ORDER BY c.checkpoint_id DESC
    LIMIT 1
) latest ON TRUE
WHERE latest.has_messages
ORDER BY latest.ts DESC NULLS LAST, a.id DESC
LIMIT %s
"""

_SAMPLE_MESSAGE_THREADS_FROM_CHECKPOINTS = """
WITH RECURSIVE distinct_threads(thread_id) AS (
    (
        SELECT thread_id
        FROM checkpoints
        ORDER BY thread_id DESC
        LIMIT 1
    )
    UNION ALL
    SELECT next_t.thread_id
    FROM distinct_threads dt
    CROSS JOIN LATERAL (
        SELECT c.thread_id
        FROM checkpoints c
        WHERE c.thread_id < dt.thread_id
        ORDER BY c.thread_id DESC
        LIMIT 1
    ) next_t
),
numeric_threads AS MATERIALIZED (
    SELECT thread_id
    FROM distinct_threads
    WHERE thread_id ~ '^[0-9]+$'
    LIMIT %s
)
SELECT t.thread_id
FROM numeric_threads t
JOIN LATERAL (
    SELECT (c.checkpoint->>'ts')::timestamptz AS ts,
           c.checkpoint->'channel_versions' ? 'messages' AS has_messages
    FROM checkpoints c
    WHERE c.thread_id = t.thread_id
      AND c.checkpoint_ns = ''
    ORDER BY c.checkpoint_id DESC
    LIMIT 1
) latest ON TRUE
WHERE latest.has_messages
ORDER BY latest.ts DESC NULLS LAST, t.thread_id DESC
LIMIT %s
"""


@dataclass(frozen=True)
class _ThreadRow:
    thread_id: str


@dataclass(frozen=True)
class _LatestRow:
    checkpoint_id: str
    ts: datetime | None
    key: str | None
    value: str | None


@dataclass(frozen=True)
class _BlobRow:
    channel: str
    version: str
    blob_type: str | None
    blob: bytes | memoryview | None


@dataclass(frozen=True)
class _WriteRow:
    channel: str
    blob_type: str | None
    blob: bytes | memoryview | None


@dataclass(frozen=True)
class _Regclass:
    reg: str | None


@dataclass(frozen=True)
class TypeCensus:
    threads: int
    blobs: int
    writes: int
    other_forms: int
    scanned_bytes: int
    oldest_ts: datetime | None
    newest_ts: datetime | None
    types: tuple[str, ...]
    retired: tuple[str, ...]
    revived: tuple[str, ...]
    unknown: tuple[str, ...]
    undecodable: tuple[str, ...]

    def failure(self) -> str | None:
        if self.threads == 0:
            return "the restored store holds no checkpoint to census"
        if self.blobs + self.writes == 0:
            return f"the {self.threads} sampled conversations exposed no checkpoint row to read"
        if self.undecodable:
            return "checkpoint rows this build cannot decode: " + "; ".join(self.undecodable[:5])
        if self.unknown:
            return (
                "checkpoint rows name classes this build can neither load nor account for: "
                + ", ".join(self.unknown)
                + " — either the class exists and belongs in the allowlist, or its writing"
                " code is gone and belongs in the retired registry"
            )
        if self.revived:
            return (
                "classes the retired registry lists are importable in this build: "
                + ", ".join(self.revived)
                + " — either the class came back (un-retire it, and let the allowlist name it)"
                " or the entry is stale"
            )
        return None

    def summary(self) -> str:
        window = "no window"
        if self.oldest_ts is not None and self.newest_ts is not None:
            window = f"{self.oldest_ts:%Y-%m-%d}…{self.newest_ts:%Y-%m-%d}"
        copied = f", {self.other_forms} non-msgpack" if self.other_forms else ""
        return (
            f"type census: {len(self.types)} types over {self.threads} conversations"
            f" ({window}), {self.blobs} blobs + {self.writes} writes"
            f" = {format_bytes(self.scanned_bytes)}{copied}, {len(self.unknown)} unknown,"
            f" {len(self.retired)} retired ({len(self.revived)} revived)"
        )


@dataclass
class _Tally:
    threads: int = 0
    blobs: int = 0
    writes: int = 0
    other_forms: int = 0
    scanned_bytes: int = 0
    oldest_ts: datetime | None = None
    newest_ts: datetime | None = None
    registry: tuple[RetiredCheckpointType, ...] = RETIRED_CHECKPOINT_MSGPACK_TYPES
    observed: set[tuple[str, str]] = field(default_factory=set)
    retired: set[tuple[str, str]] = field(default_factory=set)
    retired_rows: dict[tuple[str, str], bytes] = field(default_factory=dict)
    undecodable: list[str] = field(default_factory=list)

    def conversation(self, written_at: datetime | None) -> None:
        self.threads += 1
        if written_at is None:
            return
        if self.oldest_ts is None or written_at < self.oldest_ts:
            self.oldest_ts = written_at
        if self.newest_ts is None or written_at > self.newest_ts:
            self.newest_ts = written_at

    def row(
        self,
        blob_type: str | None,
        blob: bytes | memoryview | None,
        *,
        where: str,
    ) -> None:
        if blob is None:
            return
        self.scanned_bytes += len(blob)
        if blob_type != "msgpack":
            self.other_forms += 1
            return
        raw = bytes(blob)
        try:
            named = observed_checkpoint_types(raw)
        except ormsgpack.MsgpackDecodeError as exc:
            self.undecodable.append(f"{where}: {exc}")
            return
        for key in named:
            self.observed.add(key)
            if _entry_for(key, self.registry) is not None:
                self.retired.add(key)
                self.retired_rows.setdefault(key, raw)


def _entry_for(
    key: tuple[str, str], registry: tuple[RetiredCheckpointType, ...]
) -> RetiredCheckpointType | None:
    for entry in registry:
        if entry.key == key:
            return entry
    return None


def _rendered(keys: set[tuple[str, str]] | frozenset[tuple[str, str]]) -> tuple[str, ...]:
    return tuple(sorted(f"{module}.{name}" for module, name in keys))


def _revived(
    retired_rows: Mapping[tuple[str, str], bytes],
    *,
    reader: CheckpointSerializer,
    allowed: frozenset[tuple[str, str]] = READER_CHECKPOINT_MSGPACK_TYPES,
) -> set[tuple[str, str]]:
    revived: set[tuple[str, str]] = set()
    for key, blob in retired_rows.items():
        if key in allowed or _builds_with(reader, key, blob):
            revived.add(key)
    return revived


def _builds_with(reader: CheckpointSerializer, key: tuple[str, str], blob: bytes) -> bool:
    widened = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES | {key})
    try:
        return widened.loads_typed(("msgpack", blob)) != reader.loads_typed(("msgpack", blob))
    except (ImportError, AttributeError, TypeError, ValueError, ormsgpack.MsgpackDecodeError):
        return False


def table_exists(conn: Connection, table: str) -> bool:
    row = query_one(conn, _Regclass, "SELECT to_regclass(%s) AS reg", (table,))
    return row is not None and row.reg == table


def _merge_thread_ids(
    target: list[str], seen: set[str], rows: list[_ThreadRow], *, limit: int
) -> None:
    for row in rows:
        if row.thread_id in seen:
            continue
        seen.add(row.thread_id)
        target.append(row.thread_id)
        if len(target) >= limit:
            return


def _select_census_threads(conn: Connection, *, limit: int) -> list[str]:
    if limit <= 0:
        return []
    selected: list[str] = []
    seen: set[str] = set()
    if table_exists(conn, "agents_meta"):
        _merge_thread_ids(
            selected,
            seen,
            query_all(conn, _ThreadRow, _CENSUS_THREADS_FROM_META, (limit,)),
            limit=limit,
        )
    if len(selected) < limit and table_exists(conn, "agents"):
        _merge_thread_ids(
            selected,
            seen,
            query_all(conn, _ThreadRow, _CENSUS_THREADS_FROM_AGENTS, (limit,)),
            limit=limit,
        )
    if not selected:
        _merge_thread_ids(
            selected,
            seen,
            query_all(conn, _ThreadRow, _CENSUS_THREADS_FROM_CHECKPOINTS, (limit,)),
            limit=limit,
        )
    return selected


def select_sample_message_threads(
    conn: Connection, *, limit: int = _SAMPLE_MESSAGE_THREADS_LIMIT
) -> list[str]:
    if limit <= 0:
        return []
    selected: list[str] = []
    seen: set[str] = set()
    if table_exists(conn, "agents_meta"):
        _merge_thread_ids(
            selected,
            seen,
            query_all(conn, _ThreadRow, _SAMPLE_MESSAGE_THREADS_FROM_META, (limit,)),
            limit=limit,
        )
    if len(selected) < limit and table_exists(conn, "agents"):
        window = max(_SAMPLE_AGENT_FALLBACK_WINDOW, limit)
        _merge_thread_ids(
            selected,
            seen,
            query_all(conn, _ThreadRow, _SAMPLE_MESSAGE_THREADS_FROM_AGENTS, (window, limit)),
            limit=limit,
        )
    if not selected:
        window = max(_SAMPLE_AGENT_FALLBACK_WINDOW, limit)
        _merge_thread_ids(
            selected,
            seen,
            query_all(conn, _ThreadRow, _SAMPLE_MESSAGE_THREADS_FROM_CHECKPOINTS, (window, limit)),
            limit=limit,
        )
    return selected


def census_checkpoint_types(
    conn: Connection,
    *,
    threads: int = CENSUS_THREADS,
    retired: tuple[RetiredCheckpointType, ...] = RETIRED_CHECKPOINT_MSGPACK_TYPES,
) -> TypeCensus:
    tally = _Tally(registry=retired)
    for thread_id in _select_census_threads(conn, limit=threads):
        rows = query_all(conn, _LatestRow, _CENSUS_LATEST_CHECKPOINT, (thread_id,))
        if not rows:
            continue
        checkpoint_id = rows[0].checkpoint_id
        tally.conversation(rows[0].ts)
        wanted = [(row.key, str(row.value)) for row in rows if row.key is not None]
        if wanted:
            blob_rows = query_all(
                conn,
                _BlobRow,
                _CENSUS_BLOBS,
                (
                    [channel for channel, _ in wanted],
                    [version for _, version in wanted],
                    thread_id,
                    "",
                ),
            )
            tally.blobs += len(blob_rows)
            for blob_row in blob_rows:
                where = f"thread {thread_id} channel {blob_row.channel}"
                tally.row(blob_row.blob_type, blob_row.blob, where=where)
        write_rows = query_all(conn, _WriteRow, _CENSUS_WRITES, (thread_id, "", checkpoint_id))
        tally.writes += len(write_rows)
        for write_row in write_rows:
            where = f"thread {thread_id} channel {write_row.channel}"
            tally.row(write_row.blob_type, write_row.blob, where=where)
    unknown = {
        key
        for key in tally.observed
        if checkpoint_type_status(key, retired=retired) not in {"allowed", "retired"}
    }
    revived = _revived(
        tally.retired_rows,
        reader=CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES),
    )
    return TypeCensus(
        threads=tally.threads,
        blobs=tally.blobs,
        writes=tally.writes,
        other_forms=tally.other_forms,
        scanned_bytes=tally.scanned_bytes,
        oldest_ts=tally.oldest_ts,
        newest_ts=tally.newest_ts,
        types=_rendered(tally.observed),
        retired=_rendered(tally.retired),
        revived=_rendered(revived),
        unknown=_rendered(unknown),
        undecodable=tuple(tally.undecodable),
    )
