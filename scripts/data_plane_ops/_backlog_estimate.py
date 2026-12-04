from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psycopg

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.history.transcript_timeline.record.harness import reply_key
from base.api_contracts.agent_contract import Harness
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import aquery_all
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import FileRow, Position, UnreadRows, rows_after
from base.paths import harness_sessions_dir
from services.agent_runner.agent_host.runtime_timeline import (
    active_scope,
    external_timeline_origin,
    item_kind,
    publication_intent,
)
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import available
from services.agent_runner.agent_host.scheduling.record_recovery.locators import (
    locate_session,
    validate_session_id,
)
from services.agent_runner.agent_host.scheduling.record_recovery.timeline import project_record_rows

_READ_CHUNK_BYTES = 2 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _EndedTailRow:
    agent_id: int
    machine: str
    epoch: int
    harness: str
    session_id: str | None
    locator: str | None
    complete_position: int | None
    end_offset: int | None


@dataclass(frozen=True, slots=True)
class _UnboundTargetRow:
    agent_id: int
    machine: str
    epoch: int
    harness: str
    session_id: str | None
    source_start: int | None
    source_end: int | None
    category: str


@dataclass(frozen=True, slots=True)
class _ExistingPubKey:
    business_key: str


@dataclass(frozen=True, slots=True)
class BacklogEstimateRow:
    agent_id: int
    machine: str
    epoch: int
    harness: str
    category: str
    original_date: str
    new_publications: int


@dataclass(frozen=True, slots=True)
class BacklogEstimateNote:
    agent_id: int
    machine: str
    epoch: int
    category: str
    detail: str


@dataclass(frozen=True, slots=True)
class BacklogEstimateReport:
    rows: tuple[BacklogEstimateRow, ...]
    notes: tuple[BacklogEstimateNote, ...]

    @property
    def total_publications(self) -> int:
        return sum(row.new_publications for row in self.rows)


async def _load_ended_tails(
    conn: psycopg.AsyncConnection, machine: str | None
) -> list[_EndedTailRow]:
    if machine is None:
        return await aquery_all(
            conn,
            _EndedTailRow,
            """
            SELECT b.agent_id, a.machine, b.epoch, b.harness, b.session_id,
                   w.locator, w.complete_position,
                   COALESCE(w.range_end, e.source_end) AS end_offset
            FROM runtime_record_bindings b
            JOIN agents_meta a ON a.id = b.agent_id
            JOIN agent_harness_epochs e ON (e.agent_id, e.seq) = (b.agent_id, b.epoch)
            JOIN agent_runtime_streams s ON s.agent_id = b.agent_id AND s.active
            LEFT JOIN runtime_source_watermarks w
              ON w.binding_id = b.binding_id AND w.source_kind = 'record'
            WHERE b.state IN ('active', 'recovering')
              AND (e.ended_at IS NOT NULL OR b.state = 'recovering')
            ORDER BY a.machine, b.agent_id, b.epoch
            """,
        )
    return await aquery_all(
        conn,
        _EndedTailRow,
        """
        SELECT b.agent_id, a.machine, b.epoch, b.harness, b.session_id,
               w.locator, w.complete_position,
               COALESCE(w.range_end, e.source_end) AS end_offset
        FROM runtime_record_bindings b
        JOIN agents_meta a ON a.id = b.agent_id
        JOIN agent_harness_epochs e ON (e.agent_id, e.seq) = (b.agent_id, b.epoch)
        JOIN agent_runtime_streams s ON s.agent_id = b.agent_id AND s.active
        LEFT JOIN runtime_source_watermarks w
          ON w.binding_id = b.binding_id AND w.source_kind = 'record'
        WHERE a.machine = %s
          AND b.state IN ('active', 'recovering')
          AND (e.ended_at IS NOT NULL OR b.state = 'recovering')
        ORDER BY a.machine, b.agent_id, b.epoch
        """,
        (machine,),
    )


async def _load_unbound_targets(
    conn: psycopg.AsyncConnection, machine: str | None
) -> list[_UnboundTargetRow]:
    base_sql = """
        SELECT e.agent_id, a.machine, e.seq AS epoch, e.harness, e.session_id,
               e.source_start, e.source_end,
               CASE WHEN e.ended_at IS NULL THEN 'open_unbound_epoch'
                    ELSE 'ended_unbound_epoch' END AS category
        FROM agent_harness_epochs e
        JOIN agents_meta a ON a.id = e.agent_id
        JOIN agent_runtime_streams s ON s.agent_id = e.agent_id AND s.active
        WHERE e.harness <> 'meiva'
          AND NOT EXISTS (
              SELECT 1 FROM runtime_record_bindings b
              WHERE b.agent_id = e.agent_id AND b.epoch = e.seq
                AND b.state IN ('launch_pending', 'active', 'recovering')
          )
          AND (
              e.ended_at IS NULL
              OR (
                  e.source_start IS NOT NULL AND e.source_end IS NOT NULL
                  AND e.source_start < e.source_end
                  AND e.seq >= COALESCE(
                      (SELECT MIN(b2.epoch) FROM runtime_record_bindings b2
                       WHERE b2.agent_id = e.agent_id),
                      0
                  )
              )
          )
    """
    if machine is None:
        return await aquery_all(
            conn, _UnboundTargetRow, base_sql + " ORDER BY a.machine, e.agent_id, e.seq"
        )
    return await aquery_all(
        conn,
        _UnboundTargetRow,
        base_sql + " AND a.machine = %s ORDER BY a.machine, e.agent_id, e.seq",
        (machine,),
    )


def _locate_record_path(
    agent_id: int,
    harness: str,
    session_id: str | None,
    *,
    home: Path,
    environ: Mapping[str, str],
) -> Path | None:
    if not session_id:
        return None
    try:
        _ = Harness(harness)
        validate_session_id(session_id)
    except ValueError:
        return None
    registry = FileSessionRegistry(harness_sessions_dir(home=home))
    stored = registry.load(agent_id, harness=harness)
    if stored is not None and stored.session_id == session_id:
        record = stored
    else:
        record = SessionRecord(
            agent_id,
            session_id,
            str(home / "workspaces" / str(agent_id)),
            "",
            "",
            "",
            harness,
            1,
        )
    local = locate_session(record, environ=environ, meiva_home=home)
    if local is None or not local.record.is_file():
        return None
    return local.record


def _read_rows_in_range(path: Path, start: int, end: int | None) -> tuple[FileRow, ...]:
    size = path.stat().st_size
    stop = size if end is None else min(end, size)
    if start >= stop:
        return ()
    collected: list[FileRow] = []
    pos = start
    carry = b""
    carry_start = start
    with path.open("rb") as handle:
        _ = handle.seek(start)
        while pos < stop:
            chunk = handle.read(min(_READ_CHUNK_BYTES, stop - pos))
            if not chunk:
                break
            pos += len(chunk)
            buf = carry + chunk
            last_nl = buf.rfind(b"\n")
            if last_nl < 0:
                carry = buf
                continue
            complete = buf[: last_nl + 1]
            carry = buf[last_nl + 1 :]
            for item in rows_after(
                Position(start=0, offset=carry_start, lines=0, sha256=""), complete
            ):
                if item.row is not None:
                    collected.append(FileRow(item.start, item.end, item.row))
            carry_start += len(complete)
    return tuple(collected)


def _row_date_utc(row: Mapping[str, object]) -> str:
    raw = row.get("timestamp") or row.get("created_at")
    if isinstance(raw, str) and raw:
        try:
            normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
            return datetime.fromisoformat(normalized).astimezone(UTC).date().isoformat()
        except ValueError:
            return raw[:10]
    return "unknown"


async def _count_range_publications(
    conn: psycopg.AsyncConnection,
    *,
    agent_id: int,
    epoch: int,
    harness: str,
    session_id: str,
    path: Path,
    start: int,
    end: int | None,
    default_mode: UserDeliveryMode,
) -> Counter[str]:
    scope = await active_scope(conn, agent_id, default_mode)
    if scope is None:
        return Counter()
    rows = await asyncio.to_thread(_read_rows_in_range, path, start, end)
    if not rows:
        return Counter()
    existing = {
        row.business_key
        for row in await aquery_all(
            conn,
            _ExistingPubKey,
            "SELECT business_key FROM agent_runtime_effects "
            "WHERE agent_id = %s AND kind = 'publication'",
            (agent_id,),
        )
    }
    projected = await project_record_rows(
        conn,
        agent_id,
        harness,
        rows,
        input_keys={},
        mode=scope.mode,
        unread=UnreadRows(),
    )
    by_offset = {row.offset: row for row in rows}
    origin = external_timeline_origin(epoch, harness, session_id)
    counts: Counter[str] = Counter()
    seen: set[str] = set()
    for entry in projected.items:
        row = by_offset.get(entry.offset)
        kind = item_kind(entry.item)
        if row is None or kind is None or kind.value != "reply":
            continue
        block = int(entry.item.item_id.rsplit(".", 1)[-1])
        key = source_key(agent_id, origin, f"{entry.key}/{block}", kind.value)
        business_key = reply_key(harness, entry.key, session_id)
        if business_key in existing or business_key in seen:
            continue
        intent = publication_intent(entry.item, key, business_key, scope)
        if intent is not None:
            _ = anchor_digest(row.row)
            seen.add(business_key)
            counts[_row_date_utc(row.row)] += 1
    return counts


async def _estimate_tails(
    conn: psycopg.AsyncConnection,
    machine: str | None,
    default_mode: UserDeliveryMode,
    rows_out: list[BacklogEstimateRow],
    notes: list[BacklogEstimateNote],
) -> None:
    for tail in await _load_ended_tails(conn, machine):
        if tail.locator is None or tail.end_offset is None or tail.session_id is None:
            notes.append(
                BacklogEstimateNote(
                    tail.agent_id,
                    tail.machine,
                    tail.epoch,
                    "ended_binding_tail",
                    "missing locator/session/source_end",
                )
            )
            continue
        start = tail.complete_position or 0
        if start >= tail.end_offset:
            continue
        path = Path(tail.locator)
        if not path.is_file():
            notes.append(
                BacklogEstimateNote(
                    tail.agent_id,
                    tail.machine,
                    tail.epoch,
                    "ended_binding_tail",
                    f"record file not accessible on this host (machine={tail.machine}): {path}",
                )
            )
            continue
        counts = await _count_range_publications(
            conn,
            agent_id=tail.agent_id,
            epoch=tail.epoch,
            harness=tail.harness,
            session_id=tail.session_id,
            path=path,
            start=start,
            end=tail.end_offset,
            default_mode=default_mode,
        )
        for orig_date, count in sorted(counts.items()):
            rows_out.append(
                BacklogEstimateRow(
                    tail.agent_id,
                    tail.machine,
                    tail.epoch,
                    tail.harness,
                    "ended_binding_tail",
                    orig_date,
                    count,
                )
            )


async def _estimate_unbound(
    conn: psycopg.AsyncConnection,
    machine: str | None,
    *,
    home: Path,
    environ: Mapping[str, str],
    default_mode: UserDeliveryMode,
    rows_out: list[BacklogEstimateRow],
    notes: list[BacklogEstimateNote],
) -> None:
    for target in await _load_unbound_targets(conn, machine):
        if target.source_start is None:
            notes.append(
                BacklogEstimateNote(
                    target.agent_id,
                    target.machine,
                    target.epoch,
                    target.category,
                    "source_start is NULL (will register at current EOF; 0 historical publications)",
                )
            )
            continue
        path = await asyncio.to_thread(
            _locate_record_path,
            target.agent_id,
            target.harness,
            target.session_id,
            home=home,
            environ=environ,
        )
        if path is None or target.session_id is None:
            notes.append(
                BacklogEstimateNote(
                    target.agent_id,
                    target.machine,
                    target.epoch,
                    target.category,
                    f"record file not accessible on this host (machine={target.machine})",
                )
            )
            continue
        counts = await _count_range_publications(
            conn,
            agent_id=target.agent_id,
            epoch=target.epoch,
            harness=target.harness,
            session_id=target.session_id,
            path=path,
            start=target.source_start,
            end=target.source_end,
            default_mode=default_mode,
        )
        for orig_date, count in sorted(counts.items()):
            rows_out.append(
                BacklogEstimateRow(
                    target.agent_id,
                    target.machine,
                    target.epoch,
                    target.harness,
                    target.category,
                    orig_date,
                    count,
                )
            )


async def estimate_backlog_publications(
    dsn: str,
    *,
    home: Path,
    environ: Mapping[str, str],
    machine: str | None = None,
    default_mode: UserDeliveryMode = UserDeliveryMode.PREFIX,
) -> BacklogEstimateReport:
    rows_out: list[BacklogEstimateRow] = []
    notes: list[BacklogEstimateNote] = []
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        if not await available(conn):
            return BacklogEstimateReport((), ())
        await _estimate_tails(conn, machine, default_mode, rows_out, notes)
        await _estimate_unbound(
            conn,
            machine,
            home=home,
            environ=environ,
            default_mode=default_mode,
            rows_out=rows_out,
            notes=notes,
        )
    return BacklogEstimateReport(tuple(rows_out), tuple(notes))


def format_backlog_report(report: BacklogEstimateReport) -> str:
    lines = [f"estimated_new_publications_total={report.total_publications}"]
    if not report.rows:
        lines.append("  (no new backlog publications detected on accessible files)")
    for row in report.rows:
        lines.append(
            f"  agent={row.agent_id} machine={row.machine} epoch={row.epoch} "
            f"harness={row.harness} category={row.category} "
            f"date={row.original_date} publications={row.new_publications}"
        )
    for note in report.notes:
        lines.append(
            f"  note agent={note.agent_id} machine={note.machine} epoch={note.epoch} "
            f"category={note.category}: {note.detail}"
        )
    return "\n".join(lines)
