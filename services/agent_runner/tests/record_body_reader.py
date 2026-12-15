from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import file_digest
from pathlib import Path
from stat import S_ISREG
from uuid import UUID

import zstandard
from psycopg_pool import ConnectionPool

from base.agents.history.runtime_locators import RecordBodyBatch
from base.agents.history.timeline_item import TimelineItem
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.fork_floor import (
    fork_floor_path,
    read_fork_floor,
)
from base.agents.history.transcript_timeline.record.harness import (
    compressed_file,
    record_file,
    session_file,
    wire_id,
)
from base.agents.history.transcript_timeline.record.read import LoadSent, read_sealed_record_bodies
from base.agents.history.transcript_timeline.sent import (
    RecordInputScope,
    load_sent_rows,
    sent_inputs,
)
from base.api_contracts.runtime_event import RuntimeBodyState
from base.db.rows import query_all, query_one
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import InputBindingLocation
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.entries import InputRow
from base.lm.harness.session.transcript.record_file import (
    RecordFile,
    RecordReadBudgetError,
    UnreadRows,
    ZstdRecordFile,
)
from base.paths import harness_sessions_dir, is_historical_record
from ops.rpc_schemas import HarnessTimelineReadRequest, RecordBodyBatchResult


@dataclass(frozen=True, slots=True)
class _InputBindingScope:
    managed: bool
    local_bindings: list[UUID]


@dataclass(frozen=True, slots=True)
class VerifiedRecordBinding:
    locator: str
    state: str
    source_identity: str
    is_fork: bool
    start_anchor: str


type ArchiveStamp = tuple[int, int, int, int, int]


def _read_record_bodies(
    batch: RecordBodyBatch,
    *,
    start_anchor: str,
    file: RecordFile,
    binding_is_current: Callable[[], bool],
    policy: ReplyPolicy,
    load_sent: LoadSent,
    unread: UnreadRows,
) -> RecordBodyBatchResult:
    pending = RuntimeBodyState.REVISION_PENDING
    try:
        items = read_sealed_record_bodies(
            file,
            batch,
            start_anchor=start_anchor,
            policy=policy,
            render_tool=format_tool_use,
            load_sent=load_sent,
            unread=unread,
        )
    except RecordReadBudgetError:
        return RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.BUDGET_EXHAUSTED)
    except (FileNotFoundError, zstandard.ZstdError):
        return RecordBodyBatchResult.from_batch(batch, pending)
    if items and not binding_is_current():
        items = {}
    return RecordBodyBatchResult.from_batch(batch, pending, items)


def _provider_record_file(
    pool: ConnectionPool,
    agent_id: int,
    harness: str,
    session_id: str,
    path: Path,
    *,
    binding_id: UUID | None = None,
    machine: str | None = None,
) -> RecordFile:
    if harness != "antigravity":
        return record_file(harness, path)
    with pool.connection() as conn:
        present = conn.execute(
            "SELECT to_regclass('public.runtime_record_input_bindings') IS NOT NULL"
        ).fetchone()
        if present != (True,):
            return AntigravityRecordFile(path)
        scope = query_one(
            conn,
            _InputBindingScope,
            """
            WITH placement AS (
                SELECT machine, to_jsonb(m)->>'workspace_generation' AS generation
                FROM agents_meta m WHERE id=%s
            ), session_bindings AS (
                SELECT binding_id, machine FROM runtime_record_bindings
                WHERE agent_id=%s AND harness='antigravity' AND session_id=%s
            )
            SELECT (EXISTS (SELECT 1 FROM session_bindings) OR
                    EXISTS (SELECT 1 FROM placement WHERE generation IS NOT NULL)) AS managed,
                   ARRAY(
                       SELECT b.binding_id FROM session_bindings b
                       JOIN runtime_source_watermarks w USING (binding_id)
                       WHERE w.source_kind='record' AND w.locator=%s
                         AND b.machine=COALESCE(%s, (SELECT machine FROM placement), b.machine)
                         AND (%s::uuid IS NULL OR b.binding_id=%s)
                   ) AS local_bindings
            """,
            (agent_id, agent_id, session_id, str(path), machine, binding_id, binding_id),
        )
        if scope is None or not scope.local_bindings:
            authorized = scope is not None and not scope.managed and binding_id is None
            return AntigravityRecordFile(path, input_binding_authorized=authorized)
        locations = query_all(
            conn,
            InputBindingLocation,
            """
            SELECT DISTINCT ON (i.key,i.original_offset)
                i.key,i.original_offset,i.current_offset,i.row_digest
            FROM runtime_record_input_bindings i
            JOIN runtime_record_bindings b USING (binding_id)
            WHERE b.binding_id=ANY(%s)
            ORDER BY i.key,i.original_offset,b.epoch DESC,b.process_generation DESC,b.revision DESC
            """,
            (scope.local_bindings,),
        )
    return AntigravityRecordFile(path, committed_inputs=locations)


def _archive_stamp(path: Path) -> ArchiveStamp | None:
    try:
        stamp = path.stat()
        if not S_ISREG(stamp.st_mode) or stamp.st_mode & 0o222 or path.resolve(strict=True) != path:
            return None
        return (stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns)
    except OSError:
        return None


def _verified_archive(path: Path, binding: VerifiedRecordBinding) -> ArchiveStamp | None:
    if binding.state != "sealed" or not binding.source_identity.startswith("archive:"):
        return None
    stamp = _archive_stamp(path)
    if stamp is None:
        return None
    expected = binding.source_identity.removeprefix("archive:")
    try:
        with path.open("rb") as stream:
            actual = file_digest(stream, "sha256").hexdigest()
    except OSError:
        return None
    if expected == actual and _archive_stamp(path) == stamp:
        return stamp
    return None


def _archived_session_file(
    batch: RecordBodyBatch, pool: ConnectionPool, machine: str, path: Path
) -> RecordFile:
    if path.suffix == ".zst" and batch.harness == "codex":
        return ZstdRecordFile(path)
    return _provider_record_file(
        pool,
        batch.agent_id,
        batch.harness,
        batch.session_id,
        path,
        binding_id=batch.binding_id,
        machine=machine,
    )


def _local_session_file(
    batch: RecordBodyBatch,
    *,
    pool: ConnectionPool,
    home: Path,
    environ: Mapping[str, str],
    machine: str,
    path: Path,
) -> RecordFile | None:
    session = FileSessionRegistry(harness_sessions_dir(home=home)).load(
        batch.agent_id, harness=batch.harness
    )
    if session is None or session.session_id != batch.session_id:
        return None
    plain = session_file(batch.harness, environ, Path(session.cwd), batch.session_id)
    if plain == path:
        return _provider_record_file(
            pool,
            batch.agent_id,
            batch.harness,
            batch.session_id,
            path,
            binding_id=batch.binding_id,
            machine=machine,
        )
    if plain is None:
        packed = compressed_file(batch.harness, environ, batch.session_id)
        if packed is not None and packed.with_suffix("") == path:
            return ZstdRecordFile(packed)
    return None


def _body_binding(
    pool: ConnectionPool, batch: RecordBodyBatch, *, machine: str
) -> VerifiedRecordBinding | None:
    with pool.connection() as conn, conn.transaction():
        _ = conn.execute("SET TRANSACTION READ ONLY")
        present = conn.execute(
            "SELECT to_regclass('public.runtime_source_watermarks') IS NOT NULL"
        ).fetchone()
        if present is None or not present[0]:
            return None
        return query_one(
            conn,
            VerifiedRecordBinding,
            """
            SELECT w.locator, b.state, w.source_identity, b.clone_floor_ref IS NOT NULL AS is_fork,
                   CASE WHEN %s = w.epoch_start THEN w.start_anchor_digest
                        ELSE w.handoff_anchor_digest END AS start_anchor
              FROM runtime_record_bindings b
              JOIN agent_harness_epochs e ON (e.agent_id, e.seq) = (b.agent_id, b.epoch)
              JOIN runtime_source_watermarks w USING (binding_id)
             WHERE b.binding_id = %s AND b.agent_id = %s AND b.epoch = %s
               AND b.machine = %s AND b.placement_revision = %s AND b.revision = %s
               AND b.harness = %s AND e.harness = b.harness AND b.session_id = %s
               AND (e.session_id IS NULL OR e.session_id = b.session_id)
               AND b.state IN ('active', 'sealed') AND w.source_kind = 'record'
               AND w.record_revision = %s AND w.seal_id IS NOT NULL
               AND %s >= CASE WHEN EXISTS (
                    SELECT 1 FROM runtime_record_bindings archived
                    JOIN runtime_source_watermarks aw USING (binding_id)
                    WHERE archived.agent_id=b.agent_id AND archived.epoch=b.epoch
                      AND archived.state='sealed' AND aw.source_kind='record'
                      AND aw.source_identity LIKE 'archive:%%'
               ) THEN w.epoch_start ELSE GREATEST(w.epoch_start, e.source_start) END
               AND %s IN (w.epoch_start, w.handoff_end)
               AND %s <= LEAST(w.complete_position, w.range_end,
                   CASE WHEN b.state='sealed' AND w.source_identity LIKE 'archive:%%'
                        THEN NULL ELSE e.source_end END)
               AND ((%s = w.complete_position AND %s = w.anchor_digest)
                 OR (%s = w.range_end AND %s = w.end_anchor_digest)
                 OR (%s = w.handoff_end AND %s = w.handoff_anchor_digest))
            """,
            (
                batch.floor,
                batch.binding_id,
                batch.agent_id,
                batch.epoch,
                machine,
                batch.placement_revision,
                batch.binding_revision,
                batch.harness,
                batch.session_id,
                batch.record_revision,
                batch.floor,
                batch.floor,
                batch.sealed_end,
                batch.sealed_end,
                batch.seal_anchor,
                batch.sealed_end,
                batch.seal_anchor,
                batch.sealed_end,
                batch.seal_anchor,
            ),
        )


def read_harness_body_batch(
    request: HarnessTimelineReadRequest,
    *,
    pool: ConnectionPool,
    home: Path,
    environ: Mapping[str, str],
    machine: str,
    unread: UnreadRows,
) -> RecordBodyBatchResult:
    batch = request.body_batch
    if batch is None:
        raise ValueError("A body batch selector is required")
    pending = RuntimeBodyState.REVISION_PENDING
    verified = _body_binding(pool, batch, machine=machine)
    if verified is None:
        return RecordBodyBatchResult.from_batch(batch, pending)
    path = Path(verified.locator)
    archived = is_historical_record(home, batch.binding_id, path)
    archive_stamp = _verified_archive(path, verified) if archived else None
    if archived and archive_stamp is None:
        return RecordBodyBatchResult.from_batch(batch, pending)
    floor_path = (
        path.with_suffix(".floor")
        if archived
        else fork_floor_path(home, batch.agent_id, batch.harness)
    )
    floor = read_fork_floor(floor_path, session_id=batch.session_id)
    if (floor is None and verified.is_fork) or (floor is not None and floor > batch.floor):
        return RecordBodyBatchResult.from_batch(batch, pending)

    if archived:
        file = _archived_session_file(batch, pool, machine, path)
    else:
        file = _local_session_file(
            batch, pool=pool, home=home, environ=environ, machine=machine, path=path
        )

    if file is None:
        return RecordBodyBatchResult.from_batch(batch, pending)

    def binding_is_current() -> bool:
        return (
            _body_binding(pool, batch, machine=machine) == verified
            and read_fork_floor(floor_path, session_id=batch.session_id) == floor
            and (not archived or _archive_stamp(path) == archive_stamp)
        )

    def load_sent(until: datetime, wanted: Mapping[str, InputRow]) -> dict[str, list[TimelineItem]]:
        scope = RecordInputScope(batch.epoch, batch.harness, sealed_lookup=True)
        with pool.connection() as conn, conn.transaction():
            _ = conn.execute("SET TRANSACTION READ ONLY")
            rows = load_sent_rows(
                conn,
                batch.agent_id,
                until=until,
                wanted=wanted,
                wire_id=lambda key: wire_id(batch.harness, key),
                scope=scope,
            )
        return sent_inputs(rows.rows, scope=scope)

    return _read_record_bodies(
        batch,
        start_anchor=verified.start_anchor,
        file=file,
        binding_is_current=binding_is_current,
        policy=ReplyPolicy(request.explicit_visibility, request.delivery_mode),
        load_sent=load_sent,
        unread=unread,
    )
