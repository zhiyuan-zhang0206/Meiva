# meiva:link base/agents/history/docs/range-read-contracts.md
from __future__ import annotations

from collections.abc import Callable, Generator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass

import psycopg
from langchain_core.messages import BaseMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import CheckpointTuple
from psycopg.rows import DictRow, dict_row
from psycopg.types.json import Jsonb

from base.agents.history.checkpoint import CheckpointReadError, FullHistory, single_segment_history
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.closing_request import METADATA_KEY, ClosingRequest
from base.agents.history.delta_read_compat import as_messages, reconstruct_delta_messages
from base.agents.history.postgres.checkpoint_postgres_walks import (
    CheckpointQuoteBudget,
    CheckpointQuoteBudgetError,
    HistoryPostgresSaver,
)
from base.agents.history.runtime_locators import NativeBodyBatch, anchor_digest
from base.agents.history.timeline import build_timeline_items
from base.agents.history.timeline_item import ResolvedTimelineBody
from base.agents.messages.kwargs import read_meiva_kwargs
from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.runtime_event import RuntimeBodyState
from base.db import Database
from base.db.rows import query_all, query_one
from base.host.boundary.untyped import object_mapping

SEGMENT_SHAPE_METADATA_KEY = "compact_segment_shape"
_MAX_SQL_END_INDEX = 1_000_000_000

_BOUNDARY_SHAPES_SQL = """
SELECT
    c.checkpoint_id,
    CASE WHEN valid.shape IS NOT NULL THEN (valid.shape->>'head')::int END AS head_count,
    CASE WHEN valid.shape IS NOT NULL THEN (valid.shape->>'body')::int END AS body_len,
    CASE
        WHEN valid.shape IS NOT NULL
         AND %s::int IS NOT NULL
         AND (%s::int - (valid.shape->>'head')::int) >= 1
        THEN valid.shape->'ids'->>(%s::int - (valid.shape->>'head')::int - 1)
    END AS end_id_at_index
FROM checkpoints AS c
LEFT JOIN LATERAL (
    SELECT
        CASE
            WHEN jsonb_typeof(c.metadata) = 'object'
             AND jsonb_typeof(c.metadata->'compact_segment_shape') = 'object'
            THEN (
                CASE
                    WHEN c.metadata->'compact_segment_shape'->>'v' = '1'
                     AND (c.metadata->'compact_segment_shape'->>'head') IN ('0', '1')
                     AND (c.metadata->'compact_segment_shape'->>'body') ~ '^[0-9]{1,9}$'
                     AND jsonb_typeof(c.metadata->'compact_segment_shape'->'ids') = 'array'
                    THEN (
                        CASE
                            WHEN jsonb_array_length(c.metadata->'compact_segment_shape'->'ids')
                                 = (c.metadata->'compact_segment_shape'->>'body')::int
                            THEN c.metadata->'compact_segment_shape'
                        END
                    )
                END
            )
        END AS shape
) AS valid ON true
WHERE c.thread_id = %s
  AND c.checkpoint_ns = ''
  AND c.metadata->>'compact_boundary' = 'true'
ORDER BY c.checkpoint_id ASC
"""

_STAMP_SEGMENT_SHAPE_SQL = """
UPDATE checkpoints
   SET metadata = jsonb_set(
       CASE WHEN jsonb_typeof(metadata) = 'object' THEN metadata ELSE '{}'::jsonb END,
       '{compact_segment_shape}',
       %s::jsonb,
       true
   )
 WHERE thread_id = %s
   AND checkpoint_ns = ''
   AND checkpoint_id = %s
"""


class BoundaryCheckpointGoneError(ValueError):
    pass


@dataclass(frozen=True)
class _BoundaryShapeRow:
    checkpoint_id: str
    head_count: int | None
    body_len: int | None
    end_id_at_index: str | None


@dataclass(frozen=True)
class BoundarySegmentShape:
    checkpoint_id: str
    head_count: int
    body_len: int
    end_id_at_index: str | None


@dataclass(frozen=True)
class SegmentMessages:
    checkpoint_id: str
    head: SystemMessage | None
    body: tuple[BaseMessage, ...]
    closing: ClosingRequest | None = None

    @property
    def head_count(self) -> int:
        return 1 if self.head is not None else 0

    @classmethod
    def from_messages(
        cls,
        checkpoint_id: str,
        messages: Sequence[BaseMessage],
        *,
        closing: ClosingRequest | None = None,
    ) -> SegmentMessages:
        if not messages:
            return cls(checkpoint_id=checkpoint_id, head=None, body=(), closing=closing)
        if isinstance(messages[0], SystemMessage):
            return cls(
                checkpoint_id=checkpoint_id,
                head=messages[0],
                body=tuple(messages[1:]),
                closing=closing,
            )
        return cls(checkpoint_id=checkpoint_id, head=None, body=tuple(messages), closing=closing)

    def shape_payload(self) -> dict[str, object]:
        return {
            "v": 1,
            "head": self.head_count,
            "body": len(self.body),
            "ids": [_shape_message_id(msg) for msg in self.body],
        }

    def end_id_at(self, end_index: int | None) -> str | None:
        if end_index is None:
            return None
        body_pos = end_index - self.head_count - 1
        if body_pos < 0 or body_pos >= len(self.body):
            return None
        return _shape_message_id(self.body[body_pos])


def _shape_message_id(message: BaseMessage) -> str | None:
    if read_meiva_kwargs(message).get("meiva_ephemeral_message_id") is True:
        return None
    msg_id = message.id
    if not isinstance(msg_id, str) or "\x00" in msg_id:
        return None
    return msg_id


class CheckpointSegmentReader:
    # meiva:note
    # Single-connection reader for one agent's checkpoints: caches any segment reconstructed in
    # this call and lazily stamps `compact_segment_shape` on sealed boundary rows so subsequent
    # range locations never replay prior boundary delta chains.
    # meiva:link base/agents/history/docs/range-read-contracts.md

    def __init__(
        self,
        agent_id: int,
        conn: psycopg.Connection[dict[str, object]],
        saver: HistoryPostgresSaver,
    ) -> None:
        self._agent_id = agent_id
        self._thread_id = str(agent_id)
        self._conn = conn
        self._saver = saver
        self._segments: dict[str, SegmentMessages] = {}

    def read_latest(self) -> SegmentMessages | None:
        try:
            value = self._saver.get_tuple(
                {"configurable": {"thread_id": self._thread_id, "checkpoint_ns": ""}}
            )
            if value is None:
                return None
            checkpoint_id = str(value.checkpoint["id"])
            if checkpoint_id in self._segments:
                return self._segments[checkpoint_id]
            reconstruct_delta_messages(self._saver, value)
            segment = _segment_from_tuple(checkpoint_id, value)
        except CheckpointReadError:
            raise
        except Exception as exc:
            raise CheckpointReadError(
                f"latest checkpoint read failed for agent {self._agent_id}"
            ) from exc
        self._segments[checkpoint_id] = segment
        return segment

    def read_segment(self, checkpoint_id: str) -> SegmentMessages:
        if checkpoint_id in self._segments:
            return self._segments[checkpoint_id]
        try:
            value = self._saver.get_tuple(
                {
                    "configurable": {
                        "thread_id": self._thread_id,
                        "checkpoint_ns": "",
                        "checkpoint_id": checkpoint_id,
                    }
                }
            )
            if value is not None:
                reconstruct_delta_messages(self._saver, value)
                segment = _segment_from_tuple(checkpoint_id, value)
            else:
                segment = None
        except CheckpointReadError:
            raise
        except Exception as exc:
            raise CheckpointReadError(
                f"checkpoint {checkpoint_id} read failed for agent {self._agent_id}"
            ) from exc
        if segment is None:
            raise CheckpointReadError(
                f"checkpoint {checkpoint_id} missing for agent {self._agent_id}"
            )
        self._segments[checkpoint_id] = segment
        return segment

    def load_boundary_shapes(
        self,
        *,
        end_index: int | None = None,
        up_to_checkpoint_id: str | None = None,
    ) -> tuple[BoundarySegmentShape, ...]:
        sql_end = (
            end_index if end_index is not None and 0 <= end_index <= _MAX_SQL_END_INDEX else None
        )
        try:
            rows = query_all(
                self._conn,
                _BoundaryShapeRow,
                _BOUNDARY_SHAPES_SQL,
                (sql_end, sql_end, sql_end, self._thread_id),
            )
        except Exception as exc:
            raise CheckpointReadError(
                f"compaction boundary metadata read failed for agent {self._agent_id}"
            ) from exc
        if up_to_checkpoint_id is not None:
            stop = next(
                (i for i, row in enumerate(rows) if row.checkpoint_id == up_to_checkpoint_id),
                None,
            )
            if stop is None:
                raise BoundaryCheckpointGoneError(up_to_checkpoint_id)
            rows = rows[: stop + 1]
        shapes: list[BoundarySegmentShape] = []
        for row in rows:
            if row.head_count is not None and row.body_len is not None:
                shapes.append(
                    BoundarySegmentShape(
                        checkpoint_id=row.checkpoint_id,
                        head_count=row.head_count,
                        body_len=row.body_len,
                        end_id_at_index=row.end_id_at_index,
                    )
                )
                continue
            segment = self.read_segment(row.checkpoint_id)
            self._stamp_segment_shape(row.checkpoint_id, segment)
            shapes.append(
                BoundarySegmentShape(
                    checkpoint_id=row.checkpoint_id,
                    head_count=segment.head_count,
                    body_len=len(segment.body),
                    end_id_at_index=segment.end_id_at(end_index),
                )
            )
        return tuple(shapes)

    def _stamp_segment_shape(self, checkpoint_id: str, segment: SegmentMessages) -> None:
        try:
            self._conn.execute(
                _STAMP_SEGMENT_SHAPE_SQL,
                (Jsonb(segment.shape_payload()), self._thread_id, checkpoint_id),
            )
        except (psycopg.errors.InsufficientPrivilege, psycopg.errors.ReadOnlySqlTransaction):
            return
        except Exception as exc:
            raise CheckpointReadError(
                f"checkpoint {checkpoint_id} shape stamp failed for agent {self._agent_id}"
            ) from exc


def _segment_from_tuple(checkpoint_id: str, value: CheckpointTuple) -> SegmentMessages:
    messages = as_messages(object_mapping(value.checkpoint["channel_values"]).get("messages", []))
    metadata: Mapping[str, object] = value.metadata
    return SegmentMessages.from_messages(
        checkpoint_id,
        messages,
        closing=ClosingRequest.from_metadata(metadata.get(METADATA_KEY)),
    )


@contextmanager
def open_segment_reader(db: Database, agent_id: int) -> Generator[CheckpointSegmentReader]:
    serde = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    pool = db.pool(autocommit=True, row_factory=dict_row)
    try:
        with ExitStack() as stack:
            try:
                conn = stack.enter_context(pool.connection())
            except Exception as exc:
                raise CheckpointReadError(
                    f"checkpoint connection failed for agent {agent_id}"
                ) from exc
            yield CheckpointSegmentReader(
                agent_id,
                conn,
                HistoryPostgresSaver(conn=conn, serde=serde),
            )
    finally:
        pool.close()


def read_native_body_batch(
    conn: psycopg.Connection[DictRow],
    batch: NativeBodyBatch,
    *,
    verify_manifest: Callable[[psycopg.Connection[DictRow], NativeBodyBatch], bool],
    inputs: TimestampPolicy,
) -> tuple[ResolvedTimelineBody, ...]:
    # meiva:link base/agents/history/docs/range-read-contracts.md
    serde = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    pending = RuntimeBodyState.REVISION_PENDING
    with conn.transaction():
        _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        epoch = conn.execute(
            "SELECT 1 FROM agent_harness_epochs WHERE agent_id = %s AND seq = %s "
            "AND harness = 'meiva'",
            (batch.agent_id, batch.epoch),
        ).fetchone()
        if epoch is None or not verify_manifest(conn, batch):
            return ResolvedTimelineBody.for_locators(batch.locators, pending)
        reader = CheckpointSegmentReader(
            batch.agent_id, conn, HistoryPostgresSaver(conn=conn, serde=serde)
        )
        try:
            segment = reader.read_segment(batch.checkpoint_id)
        except CheckpointReadError:
            return ResolvedTimelineBody.for_locators(batch.locators, pending)
    messages = (*((segment.head,) if segment.head is not None else ()), *segment.body)
    if batch.sealed_end != len(messages):
        return ResolvedTimelineBody.for_locators(batch.locators, pending)
    anchors = {
        pos: anchor_digest(messages[pos].model_dump(mode="json"))
        for pos in {loc.position for loc in batch.locators}
    }
    verified = [loc for loc in batch.locators if anchors[loc.position] == loc.anchor]
    projected, _ = build_timeline_items(
        messages,
        inputs=inputs,
        start=batch.floor,
        sealed_positions={loc.position for loc in verified},
    )
    by_block = {item.item_id: item for item in projected}
    items = {
        loc.seq: item
        for loc in verified
        if (item := by_block.get(f"{loc.position}.{loc.block}")) is not None
    }
    return ResolvedTimelineBody.for_locators(batch.locators, pending, items)


def read_checkpoint_segment(db: Database, agent_id: int, checkpoint_id: str) -> FullHistory:
    with open_segment_reader(db, agent_id) as reader:
        segment = reader.read_segment(checkpoint_id)
    messages = [
        *((segment.head,) if segment.head is not None else ()),
        *segment.body,
    ]
    history = single_segment_history(messages)
    return history._replace(segment_closings=(segment.closing,))


# meiva:link base/agents/history/docs/checkpoint-replay.md
_QUOTE_SEGMENTS = 8
_QUOTE_BYTES = 16 * 1024 * 1024
_QUOTE_REPLAY_ROWS = 4096
_QUOTE_TRANSACTION_TIMEOUT = "5s"

_QUOTE_CHECKPOINT_COST_SQL = """
WITH target AS (
    SELECT thread_id, checkpoint_id, parent_checkpoint_id, checkpoint, metadata
    FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id = %s
), payloads AS (
    SELECT octet_length(checkpoint::text) + octet_length(metadata::text) AS size FROM target
    UNION ALL
    SELECT octet_length(b.blob)
    FROM target c CROSS JOIN LATERAL jsonb_each_text(c.checkpoint -> 'channel_versions') AS ver
    JOIN checkpoint_blobs b ON b.thread_id = c.thread_id AND b.checkpoint_ns = ''
        AND b.channel = ver.key AND b.version = ver.value
    UNION ALL
    SELECT octet_length(w.blob) FROM target c JOIN checkpoint_writes w ON w.thread_id = c.thread_id
    WHERE (w.checkpoint_ns = '' AND w.checkpoint_id = c.checkpoint_id) OR
        ((c.checkpoint->>'v')::int < 4 AND w.checkpoint_id = c.parent_checkpoint_id
            AND w.channel = '__pregel_tasks')
)
SELECT coalesce(sum(size), 0) AS size, count(*) AS rows FROM payloads
"""


@dataclass(frozen=True)
class _QuoteCheckpointId:
    checkpoint_id: str


@dataclass(frozen=True)
class _QuoteCheckpointCost:
    size: int
    rows: int


def checkpoint_quote_exists(
    db: Database, agent_id: int, match: Callable[[list[BaseMessage]], bool]
) -> bool:
    pool = db.pool(autocommit=True, row_factory=dict_row)
    try:
        with pool.connection() as conn, conn.transaction():
            _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            _ = conn.execute(
                "SELECT set_config('transaction_timeout', %s, true)", (_QUOTE_TRANSACTION_TIMEOUT,)
            )
            budget = CheckpointQuoteBudget(_QUOTE_BYTES, _QUOTE_REPLAY_ROWS)
            saver = HistoryPostgresSaver(
                conn,
                serde=CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES),
                quote_budget=budget,
            )
            return _search_quote_checkpoints(
                conn,
                agent_id,
                lambda checkpoint_id: _read_quote_checkpoint(
                    conn, saver, agent_id, checkpoint_id, budget
                ),
                match,
            )
    except Exception as exc:
        raise CheckpointReadError(f"checkpoint quote read failed for agent {agent_id}") from exc
    finally:
        pool.close()


def _search_quote_checkpoints(
    conn: psycopg.Connection[DictRow],
    agent_id: int,
    read: Callable[[str], list[BaseMessage]],
    match: Callable[[list[BaseMessage]], bool],
) -> bool:
    latest = query_one(
        conn,
        _QuoteCheckpointId,
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s AND checkpoint_ns='' ORDER BY checkpoint_id DESC LIMIT 1",
        (str(agent_id),),
    )
    if latest is None or match(read(latest.checkpoint_id)):
        return latest is not None
    boundaries = query_all(
        conn,
        _QuoteCheckpointId,
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s AND checkpoint_ns='' "
        "AND checkpoint_id < %s AND metadata->>'compact_boundary'='true' "
        "ORDER BY checkpoint_id DESC LIMIT %s",
        (str(agent_id), latest.checkpoint_id, _QUOTE_SEGMENTS + 1),
    )
    for boundary in boundaries[:_QUOTE_SEGMENTS]:
        messages = read(boundary.checkpoint_id)
        if messages and isinstance(messages[0], SystemMessage) and match(messages[1:]):
            return True
    if len(boundaries) > _QUOTE_SEGMENTS:
        raise CheckpointQuoteBudgetError("The checkpoint quote exceeds its retained segment budget")
    return False


def _read_quote_checkpoint(
    conn: psycopg.Connection[DictRow],
    saver: HistoryPostgresSaver,
    agent_id: int,
    checkpoint_id: str,
    budget: CheckpointQuoteBudget,
) -> list[BaseMessage]:
    cost = query_one(
        conn, _QuoteCheckpointCost, _QUOTE_CHECKPOINT_COST_SQL, (str(agent_id), checkpoint_id)
    )
    if cost is None:
        raise CheckpointReadError("The checkpoint read cost was not returned")
    budget.take_rows(cost.rows)
    budget.take_bytes(cost.size)
    config: RunnableConfig = {
        "configurable": {"thread_id": str(agent_id), "checkpoint_id": checkpoint_id}
    }
    value = saver.get_tuple(config)
    if value is None:
        return []
    _ = reconstruct_delta_messages(saver, value)
    return as_messages(object_mapping(value.checkpoint["channel_values"]).get("messages", []))
