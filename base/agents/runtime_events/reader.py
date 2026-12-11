from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from psycopg import Connection, sql
from psycopg.rows import class_row, tuple_row

from base.agents.history.runtime_locators import (
    MAX_BODY_BATCH,
    NativeBodyBatch,
    NativeBodyLocator,
    RecordBodyBatch,
    RecordBodyLocator,
)
from base.agents.runtime_events.model import (
    FAULTS,
    GAP_REASONS,
    key_bytes,
    turn_boundary_key,
    wire_key,
)
from base.agents.runtime_events.pickup_order import BEFORE_PICKUP
from base.api_contracts.runtime_event import (
    EXECUTION_FAULT_REASON,
    RuntimeBodyState,
    RuntimeEventBody,
    RuntimeEventKind,
    RuntimeEventV2,
    RuntimeFaultBody,
    RuntimeGapBody,
    RuntimeInputAckBody,
    RuntimeMembershipBody,
    RuntimeProvenance,
    RuntimeSourceIdentity,
    RuntimeTextBody,
    RuntimeTimingBody,
    format_utc_ms,
)
from base.db.transaction import AsyncConnectionSource
from base.deploy.schema.forward_markers import RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES


@dataclass(frozen=True)
class Stream:
    last_seq: int
    retention_floor: int
    epoch: int
    context_id: UUID


@dataclass(frozen=True)
class EventRow:
    agent_id: int
    seq: int
    epoch: int
    context_id: UUID
    kind: str
    source_key: bytes
    turn_id: UUID | None
    block_id: UUID | None
    provenance: str
    quote_eligible: bool
    binding_id: UUID | None
    checkpoint_id: str | None
    start_pos: int | None
    end_pos: int | None
    block_pos: int | None
    anchor_digest: bytes | None
    fact_ref: int | None
    fact_code: int | None
    related_key: bytes | None
    member_from: int | None
    member_to: int | None
    started_at: datetime | None
    ended_at: datetime | None
    timed_human_pickup: bool = False
    before_pickup_id: int | None = None
    before_terminal_seq: int | None = None
    from_harness: str | None = None
    to_harness: str | None = None
    switch_model: str | None = None
    switch_reason: str | None = None
    record_body_unavailable: bool = False

    @property
    def has_inbox_input(self) -> bool:
        return self.kind == RuntimeEventKind.INPUT_ACK and self.block_id is not None

    @property
    def can_quote(self) -> bool:
        return (self.quote_eligible and not self.record_body_unavailable) or self.has_inbox_input

    def event(
        self,
        body: RuntimeEventBody | None = None,
        *,
        state: RuntimeBodyState | None = None,
        source_identity: RuntimeSourceIdentity | None = None,
        kind: RuntimeEventKind | None = None,
        display_key: str | None = None,
    ) -> RuntimeEventV2:
        if body is None and kind is None:
            body = self._control_body()
        if body is not None:
            state = RuntimeBodyState.AVAILABLE
        elif state is None:
            state = (
                RuntimeBodyState.REVISION_PENDING
                if self.binding_id is not None or self.checkpoint_id is not None
                else RuntimeBodyState.NO_BODY
            )
        return RuntimeEventV2(
            schema_version=2,
            agent_id=self.agent_id,
            seq=str(self.seq),
            epoch=self.epoch,
            context_id=str(self.context_id),
            kind=RuntimeEventKind(self.kind) if kind is None else kind,
            source_key=wire_key(self.source_key),
            turn_id=str(self.turn_id) if self.turn_id else None,
            block_id=str(self.block_id) if self.block_id else None,
            provenance=RuntimeProvenance(self.provenance),
            started_at=None if self.started_at is None else format_utc_ms(self.started_at),
            ended_at=None if self.ended_at is None else format_utc_ms(self.ended_at),
            body_state=state,
            body=body,
            source_identity=source_identity,
            before_pickup_id=self.before_pickup_id,
            display_key=display_key,
        )

    def _control_body(self) -> RuntimeEventBody | None:
        match self.kind:
            case "input_ack":
                if not (self.fact_ref is not None):
                    raise ValueError("Incomplete runtime index state")
                return RuntimeInputAckBody(inbound_id=self.fact_ref)
            case "context_membership":
                return RuntimeMembershipBody(
                    first_seq=str(self.member_from), last_seq=str(self.member_to)
                )
            case "timing_amendment":
                if not (self.related_key is not None and self.fact_ref is not None):
                    raise ValueError("Incomplete runtime index state")
                return RuntimeTimingBody(
                    related_source_key=wire_key(self.related_key), duration_ms=self.fact_ref
                )
            case "fault":
                if not (self.fact_code is not None):
                    raise ValueError("Incomplete runtime index state")
                code = FAULTS[self.fact_code]
                return RuntimeFaultBody(
                    code=code, reason=EXECUTION_FAULT_REASON if code == "execution" else None
                )
            case "history_gap":
                if not (self.fact_code is not None):
                    raise ValueError("Incomplete runtime index state")
                return RuntimeGapBody(reason=GAP_REASONS[self.fact_code])
            case "harness_switch":
                return RuntimeTextBody(text=self._switch_text(), source="harness_switch")
            case _:
                return None

    def _switch_text(self) -> str:
        model = f" ({self.switch_model})" if self.switch_model else ""
        if self.from_harness and self.to_harness:
            text = f"Switched harness: {self.from_harness} -> {self.to_harness}{model}"
        elif self.to_harness:
            text = f"Switched harness to {self.to_harness}{model}"
        else:
            text = "Switched harness"
        reason = (self.switch_reason or "").strip()
        return f"{text}\n\n{reason}" if reason else text

    def record_locator(self) -> RecordBodyLocator:
        if not (self.start_pos is not None and self.end_pos is not None):
            raise ValueError("Incomplete runtime index state")
        if not (self.block_pos is not None and self.anchor_digest is not None):
            raise ValueError("Incomplete runtime index state")
        return RecordBodyLocator(
            seq=str(self.seq),
            source_key=wire_key(self.source_key),
            start=self.start_pos,
            end=self.end_pos,
            block=self.block_pos,
            anchor=self.anchor_digest.hex(),
        )

    def native_locator(self) -> NativeBodyLocator:
        if not (self.start_pos is not None):
            raise ValueError("Incomplete runtime index state")
        if not (self.block_pos is not None and self.anchor_digest is not None):
            raise ValueError("Incomplete runtime index state")
        return NativeBodyLocator(
            seq=str(self.seq),
            source_key=wire_key(self.source_key),
            position=self.start_pos,
            block=self.block_pos,
            anchor=self.anchor_digest.hex(),
        )


@dataclass(frozen=True)
class RecordBinding:
    agent_id: int
    epoch: int
    harness: str
    session_id: str
    binding_id: UUID
    machine: str
    binding_revision: int
    placement_revision: int
    record_revision: str
    floor: int
    sealed_end: int
    seal_anchor: str

    def chunks(self, rows: Sequence[EventRow]) -> Iterator[list[EventRow]]:
        chunk: list[EventRow] = []
        end = 0
        for row in sorted(rows, key=lambda row: row.start_pos or 0, reverse=True):
            start, stop = row.start_pos, row.end_pos
            if (
                row.record_body_unavailable
                or start is None
                or stop is None
                or not self.floor <= start < stop <= self.sealed_end
            ):
                continue
            high = max(end, stop)
            if chunk and (
                len(chunk) >= MAX_BODY_BATCH or high - max(0, start - 1) > MAX_BLOCK_BYTES
            ):
                yield chunk
                chunk = []
                high = stop
            chunk.append(row)
            end = high
        if chunk:
            yield chunk

    def batch(self, rows: list[EventRow]) -> RecordBodyBatch:
        return RecordBodyBatch.model_validate(
            {
                "wire_version": 1,
                "agent_id": self.agent_id,
                "epoch": self.epoch,
                "harness": self.harness,
                "session_id": self.session_id,
                "binding_id": self.binding_id,
                "binding_revision": self.binding_revision,
                "placement_revision": self.placement_revision,
                "record_revision": self.record_revision,
                "floor": self.floor,
                "sealed_end": self.sealed_end,
                "seal_anchor": self.seal_anchor,
                "locators": tuple(row.record_locator() for row in rows),
            }
        )


async def active_heads(pool: AsyncConnectionSource, agent_ids: list[int]) -> dict[int, int]:
    async with pool.connection() as conn, conn.cursor(row_factory=tuple_row) as cur:
        await cur.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
        )
        if await cur.fetchone() is None:
            return {}
        await cur.execute(
            "SELECT agent_id, last_seq FROM agent_runtime_streams "
            "WHERE agent_id=ANY(%s) AND active",
            (agent_ids,),
        )
        return dict(await cur.fetchall())


def reference_delivery_active(conn: Connection, agent_id: int) -> bool:
    with conn.cursor(row_factory=tuple_row) as cur:
        _ = cur.execute(
            "SELECT count(*) = 2 FROM schema_migrations WHERE name IN (%s, %s)",
            (RUNTIME_PUBLICATION_REFERENCE, RUNTIME_TIMELINE_INDEX),
        )
        if cur.fetchone() != (True,):
            return False
    return _read_active_stream(conn, agent_id) is not None


def active_stream(conn: Connection, agent_id: int) -> Stream | None:
    if (
        conn.execute(
            "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
        ).fetchone()
        is None
    ):
        return None
    return _read_active_stream(conn, agent_id)


def _read_active_stream(conn: Connection, agent_id: int) -> Stream | None:
    with conn.cursor(row_factory=class_row(Stream)) as cur:
        _ = cur.execute(
            "SELECT last_seq, retention_floor, epoch, context_id FROM agent_runtime_streams "
            "WHERE agent_id=%s AND active",
            (agent_id,),
        )
        return cur.fetchone()


@dataclass(frozen=True)
class TurnState:
    turn_id: UUID | None
    started_at: datetime | None
    seq: int | None = None


def active_turn_state(conn: Connection, agent_id: int, stream: Stream) -> TurnState | None:
    if (
        conn.execute(
            "SELECT 1 FROM agents_meta WHERE id=%s AND status='running'", (agent_id,)
        ).fetchone()
        is None
    ):
        return None
    with conn.cursor(row_factory=class_row(TurnState)) as cur:
        cur.execute(
            """
            SELECT opened.turn_id, opened.started_at, opened.seq
            FROM (SELECT agent_id, context_id, turn_id, started_at, seq
                  FROM agent_runtime_events
                  WHERE agent_id=%s AND context_id=%s AND kind='turn_opened'
                  ORDER BY seq DESC LIMIT 1) opened
            WHERE NOT EXISTS (SELECT 1 FROM agent_runtime_events closed
                              WHERE closed.agent_id=opened.agent_id
                                AND closed.context_id=opened.context_id
                                AND closed.turn_id=opened.turn_id AND closed.kind='turn_ended'
                                AND closed.seq>opened.seq)
            """,
            (agent_id, stream.context_id),
        )
        row = cur.fetchone()
    if row is None or row.turn_id is None:
        return None
    return row


def turn_state(
    conn: Connection, agent_id: int, stream: Stream
) -> tuple[UUID | None, datetime | None]:
    row = active_turn_state(conn, agent_id, stream)
    if row is None:
        return None, None
    return row.turn_id, row.started_at


def turn_fence(
    conn: Connection,
    agent_id: int,
    turn_id: UUID,
    *,
    after: int,
    limit: int,
    context_id: UUID | None = None,
    turn_opened_seq: int | None = None,
) -> list[tuple[int, UUID | None]]:
    with conn.cursor(row_factory=tuple_row) as cur:
        if context_id is not None and turn_opened_seq is not None:
            cur.execute(
                """
                SELECT seq, block_id FROM (
                    (
                        SELECT seq, block_id FROM agent_runtime_events
                        WHERE agent_id=%s AND turn_id=%s AND seq>%s AND block_id IS NOT NULL
                          AND kind IN ('reply','reasoning','tool_call','tool_result')
                        ORDER BY seq LIMIT %s
                    )
                    UNION ALL
                    (
                        SELECT seq, block_id FROM agent_runtime_events
                        WHERE agent_id=%s AND turn_id IS NULL AND context_id=%s
                          AND seq>GREATEST(%s, %s) AND block_id IS NOT NULL
                          AND kind IN ('reply','reasoning','tool_call','tool_result')
                        ORDER BY seq LIMIT %s
                    )
                ) fenced
                ORDER BY seq LIMIT %s
                """,
                (
                    agent_id,
                    turn_id,
                    after,
                    limit,
                    agent_id,
                    context_id,
                    after,
                    turn_opened_seq,
                    limit,
                    limit,
                ),
            )
        else:
            cur.execute(
                """
                SELECT seq, block_id FROM agent_runtime_events
                WHERE agent_id=%s AND turn_id=%s AND seq>%s AND block_id IS NOT NULL
                  AND kind IN ('reply','reasoning','tool_call','tool_result')
                ORDER BY seq LIMIT %s
                """,
                (agent_id, turn_id, after, limit),
            )
        return cur.fetchall()


@dataclass(frozen=True)
class EpochExtent:
    epoch: int
    first: int
    last: int


def previous_epoch_extent(conn: Connection, agent_id: int, stream: Stream) -> EpochExtent | None:
    with conn.cursor(row_factory=class_row(EpochExtent)) as cur:
        _ = cur.execute(
            """
            SELECT previous.epoch, bounds.first, bounds.last
            FROM (
                SELECT seq AS epoch FROM agent_harness_epochs
                WHERE agent_id=%s AND seq<%s ORDER BY seq DESC LIMIT 1
            ) previous
            CROSS JOIN LATERAL (
                SELECT min(seq) AS first, max(seq) AS last FROM agent_runtime_events
                WHERE agent_id=%s AND epoch=previous.epoch AND seq>%s AND seq<=%s
            ) bounds
            WHERE bounds.first IS NOT NULL
            """,
            (agent_id, stream.epoch, agent_id, stream.retention_floor, stream.last_seq),
        )
        return cur.fetchone()


_PAGE_COLUMNS = (
    "agent_id, seq, epoch, context_id, kind, source_key, turn_id, block_id, provenance, "
    "quote_eligible, binding_id, checkpoint_id, start_pos, end_pos, block_pos, anchor_digest, "
    "fact_ref, fact_code, related_key, member_from, member_to, started_at, ended_at, record_body_unavailable"
)


def page(
    conn: Connection,
    agent_id: int,
    stream: Stream,
    *,
    first: int,
    last: int,
    epoch: int | None = None,
    edge_floor: int | None = None,
    include_pickup_order: bool = False,
) -> list[EventRow]:
    with conn.cursor(row_factory=class_row(EventRow)) as cur:
        cur.execute(
            sql.SQL(
                """
                WITH page_source AS NOT MATERIALIZED (
                    SELECT {columns},
                           CASE WHEN e.kind='input_ack' AND e.block_id IS NOT NULL
                                     AND e.turn_id IS NULL AND e.provenance='inbound'
                                     AND e.started_at=e.ended_at
                                THEN (
                                    SELECT i.source='user' FROM inbound_messages i
                                    WHERE i.id=e.fact_ref AND i.agent_id=e.agent_id AND i.kind='chat'
                                )
                           END AS human_pickup
                    FROM agent_runtime_events e
                    WHERE e.agent_id=%s AND e.visible
                      AND (%s::integer IS NULL OR e.epoch=%s)
                      AND (
                          e.kind NOT IN ('prompt', 'standing_note')
                          OR e.context_id=%s
                          OR EXISTS (
                              SELECT FROM agent_runtime_events m
                              WHERE m.agent_id=e.agent_id AND m.context_id=%s
                                AND m.kind='context_membership' AND m.seq<=%s
                                AND e.seq BETWEEN m.member_from AND m.member_to
                          )
                      )
                ), page_rows AS (
                    (SELECT {columns}, human_pickup FROM page_source WHERE seq BETWEEN %s AND %s)
                    UNION ALL
                    (SELECT {columns}, human_pickup FROM page_source
                     WHERE seq >= %s AND seq < %s AND human_pickup IS DISTINCT FROM false
                     ORDER BY seq DESC LIMIT 1)
                )
                SELECT {output_columns}, r.human_pickup IS TRUE AS timed_human_pickup,
                       o.before_pickup_id, h.from_harness, h.to_harness, h.switch_model,
                       h.switch_reason, terminal.seq AS before_terminal_seq
                FROM page_rows r
                LEFT JOIN LATERAL (
                    SELECT prev.harness AS from_harness, cur.harness AS to_harness,
                           cur.model AS switch_model, cur.reason AS switch_reason
                    FROM agent_harness_epochs cur
                    LEFT JOIN agent_harness_epochs prev
                        ON prev.agent_id=cur.agent_id AND prev.seq=cur.seq-1
                    WHERE r.kind='harness_switch' AND cur.agent_id=r.agent_id AND cur.seq=r.epoch
                ) h ON true
                LEFT JOIN LATERAL (
                    SELECT p.fact_ref AS before_pickup_id
                    FROM runtime_source_facts f
                    CROSS JOIN LATERAL (
                        SELECT concat(%s::text, lpad(r.seq::text,19,'0')) AS prefix
                    ) k
                    JOIN agent_runtime_events p ON p.agent_id=r.agent_id
                        AND p.seq=split_part(f.fact_key,':',3)::bigint
                    WHERE %s AND r.seq>=%s AND r.binding_id IS NOT NULL
                      AND r.provenance='provider' AND r.turn_id IS NOT NULL
                      AND f.binding_id=r.binding_id AND f.source_kind='record'
                      AND f.fact_key > k.prefix || ':' AND f.fact_key < k.prefix || ';'
                      AND p.seq>%s AND p.seq<r.seq AND p.visible AND p.kind='input_ack'
                      AND p.provenance='inbound' AND p.turn_id IS NULL
                      AND p.epoch=r.epoch AND p.context_id=r.context_id
                    ORDER BY f.fact_key LIMIT 1
                ) o ON true
                LEFT JOIN LATERAL (
                    SELECT t.seq FROM agent_runtime_events t
                    WHERE r.provenance='provider' AND r.turn_id IS NOT NULL
                      AND r.kind IN ('reasoning','tool_call','tool_result','reply','attachment')
                      AND t.agent_id=r.agent_id AND t.epoch=r.epoch AND t.context_id=r.context_id
                      AND t.turn_id=r.turn_id AND t.visible AND t.seq>%s
                      AND t.kind IN ('turn_ended','fault')
                    ORDER BY t.seq LIMIT 1
                ) terminal ON terminal.seq<r.seq
                ORDER BY r.seq
                """
            ).format(
                columns=sql.SQL(_PAGE_COLUMNS),
                output_columns=sql.SQL(", ").join(
                    sql.Identifier("r", name) for name in _PAGE_COLUMNS.split(", ")
                ),
            ),
            (
                agent_id,
                epoch,
                epoch,
                stream.context_id,
                stream.context_id,
                stream.last_seq,
                first,
                last,
                first if edge_floor is None else max(stream.retention_floor + 1, edge_floor),
                first,
                BEFORE_PICKUP,
                include_pickup_order,
                first,
                stream.retention_floor,
                stream.retention_floor,
            ),
        )
        return cur.fetchall()


@dataclass(frozen=True)
class PageTurnOpening:
    epoch: int
    context_id: UUID
    turn_id: UUID
    seq: int
    started_at: datetime


def page_turn_openings(
    conn: Connection, agent_id: int, stream: Stream, rows: Sequence[EventRow], *, first: int
) -> list[PageTurnOpening]:
    if first <= stream.retention_floor + 1 or not any(row.timed_human_pickup for row in rows):
        return []
    pickup_scopes: set[tuple[int, UUID]] = set()
    known: set[tuple[int, UUID, UUID]] = set()
    missing: set[tuple[int, UUID, UUID]] = set()
    for row in rows:
        scope = (row.epoch, row.context_id)
        if row.timed_human_pickup:
            pickup_scopes.add(scope)
        if row.seq < first or row.turn_id is None:
            continue
        turn = (*scope, row.turn_id)
        if row.kind == RuntimeEventKind.TURN_OPENED:
            known.add(turn)
        elif scope in pickup_scopes:
            missing.add(turn)
    missing -= known
    if not missing:
        return []

    keys = [key_bytes(turn_boundary_key(agent_id, ctx, tid, "opened")) for _, ctx, tid in missing]
    with conn.cursor(row_factory=class_row(PageTurnOpening)) as cur:
        cur.execute(
            """
            SELECT epoch,context_id,turn_id,seq,started_at FROM agent_runtime_events
            WHERE agent_id=%s AND source_key=ANY(%s) AND visible
              AND kind='turn_opened' AND provenance='host'
              AND started_at IS NOT NULL AND turn_id IS NOT NULL
              AND seq>%s AND seq<%s
            ORDER BY seq
            """,
            (agent_id, keys, stream.retention_floor, first),
        )
        return [
            row for row in cur.fetchall() if (row.epoch, row.context_id, row.turn_id) in missing
        ]


@dataclass(frozen=True)
class QuoteSequence:
    seq: int


def quote_event(conn: Connection, agent_id: int, key: bytes, seq: int | None) -> EventRow | None:
    stream = active_stream(conn, agent_id)
    if stream is None:
        return None
    with conn.cursor(row_factory=class_row(QuoteSequence)) as cur:
        cur.execute(
            """
            SELECT e.seq FROM agent_runtime_events e
            JOIN agent_harness_epochs h ON h.agent_id=e.agent_id AND h.seq=e.epoch
            WHERE e.agent_id=%s AND e.source_key=%s AND e.visible
              AND e.seq>%s AND e.seq<=%s
              AND (
                   (e.epoch=%s AND h.ended_at IS NULL)
                   OR (e.epoch<%s AND h.ended_at IS NOT NULL AND e.binding_id IS NOT NULL)
              )
            """,
            (agent_id, key, stream.retention_floor, stream.last_seq, stream.epoch, stream.epoch),
        )
        row = cur.fetchone()
    if row is None or (seq is not None and row.seq != seq):
        return None
    rows = page(conn, agent_id, stream, first=row.seq, last=row.seq)
    return rows[0] if rows and rows[0].can_quote else None


def publication_events(
    conn: Connection, agent_id: int, keys: Sequence[bytes]
) -> dict[bytes, EventRow]:
    unique_keys = list(dict.fromkeys(keys))
    if not unique_keys:
        return {}
    with conn.cursor(row_factory=class_row(EventRow)) as cur:
        cur.execute(
            """
            SELECT e.agent_id, e.seq, e.epoch, e.context_id, e.kind, e.source_key,
                   e.turn_id, e.block_id, e.provenance, e.quote_eligible, e.binding_id, e.checkpoint_id,
                   e.start_pos, e.end_pos, e.block_pos, e.anchor_digest,
                   e.fact_ref, e.fact_code, e.related_key, e.member_from, e.member_to,
                   e.started_at, e.ended_at, e.record_body_unavailable
            FROM agent_runtime_events e JOIN agent_runtime_streams s USING (agent_id)
            WHERE e.agent_id=%s AND e.source_key=ANY(%s) AND s.active
                AND e.visible AND e.kind='reply' AND e.provenance IN ('native','provider')
            ORDER BY e.seq
            """,
            (agent_id, unique_keys),
        )
        return {row.source_key: row for row in cur.fetchall()}


def publication_event(conn: Connection, agent_id: int, key: bytes) -> EventRow | None:
    return publication_events(conn, agent_id, [key]).get(key)


def record_bindings(conn: Connection, rows: list[EventRow]) -> dict[UUID, RecordBinding]:
    keys = list({row.binding_id for row in rows if row.binding_id is not None})
    if not keys:
        return {}
    with conn.cursor(row_factory=class_row(RecordBinding)) as cur:
        cur.execute(
            """
            SELECT b.agent_id,b.epoch,b.harness,b.session_id,b.binding_id,b.machine,
                   b.revision AS binding_revision,b.placement_revision,w.record_revision,
                   w.epoch_start AS floor,w.complete_position AS sealed_end,w.anchor_digest AS seal_anchor
            FROM runtime_record_bindings b JOIN runtime_source_watermarks w USING (binding_id)
            WHERE b.binding_id=ANY(%s) AND b.session_id IS NOT NULL AND w.source_kind='record'
              AND w.seal_id IS NOT NULL
            """,
            (keys,),
        )
        return {binding.binding_id: binding for binding in cur.fetchall()}


def native_manifest_visible[Row](conn: Connection[Row], batch: NativeBodyBatch) -> bool:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            """
            SELECT COUNT(*) FROM agent_runtime_events e
            JOIN agent_runtime_streams s USING (agent_id)
            WHERE e.agent_id=%s AND e.epoch=%s AND e.seq=ANY(%s)
              AND e.checkpoint_id=%s AND e.end_pos=%s AND e.visible AND s.active
            """,
            (
                batch.agent_id,
                batch.epoch,
                [int(loc.seq) for loc in batch.locators],
                batch.checkpoint_id,
                batch.sealed_end,
            ),
        )
        row = cur.fetchone()
        return row is not None and row[0] == len(batch.locators)
