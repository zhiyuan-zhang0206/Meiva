from __future__ import annotations

import base64
from collections.abc import Sequence
from hashlib import file_digest, sha256
from io import BufferedReader, BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID

import psycopg
import zstandard

from base.agents.history.transcript_timeline.record.fork_floor import (
    read_fork_floor,
    write_fork_floor,
)
from base.db.rows import query_all
from base.host.atomic_io import fsync_parent, write_bytes_atomic
from base.lm.harness.antigravity.timing_store import TimingRecord, load_timings, timing_path
from base.lm.harness.antigravity.transcript.input_store import input_locations_path, inputs_path
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, extend_jsonl_anchor
from base.paths import historical_record_path
from ops.agent_transfer.budget import WorkspaceTransferLimits, max_bundle_stream_bytes
from ops.agent_transfer.errors import (
    WorkspaceTransferConflictError,
    WorkspaceTransferTooLargeError,
)
from ops.rpc_schemas.transfer import (
    HistoricalRecordMove,
    HistoricalRecordSnapshot,
    HistoricalRecordSource,
)


def historical_sources(
    conn: psycopg.Connection, agent_id: int, machine: str
) -> list[HistoricalRecordSource]:
    if conn.execute(
        "SELECT to_regclass('public.runtime_record_bindings') IS NOT NULL"
    ).fetchone() != (True,):
        return []
    return query_all(
        conn,
        HistoricalRecordSource,
        """
        SELECT b.binding_id,b.revision,b.harness,b.session_id,b.clone_floor_ref,
               w.record_revision,w.locator,w.epoch_start,w.start_anchor_digest,
               w.handoff_end,w.handoff_anchor_digest,w.complete_position,w.anchor_digest,
               t.locator AS timing_locator,i.locator AS input_locator
        FROM runtime_record_bindings b
        JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
        JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record'
        LEFT JOIN runtime_source_watermarks t ON t.binding_id=b.binding_id AND t.source_kind='timing'
        LEFT JOIN runtime_source_watermarks i ON i.binding_id=b.binding_id AND i.source_kind='input_ledger'
        WHERE b.agent_id=%s AND b.machine=%s AND e.ended_at IS NOT NULL
          AND b.state IN ('active','sealed') AND w.seal_id IS NOT NULL
        ORDER BY b.binding_id
        """,
        (agent_id, machine),
    )


def collect_historical_records(
    sources: Sequence[HistoricalRecordSource], limits: WorkspaceTransferLimits
) -> list[HistoricalRecordSnapshot]:
    remaining = max_bundle_stream_bytes(limits)
    snapshots: list[HistoricalRecordSnapshot] = []

    def encode(raw: bytes) -> str:
        nonlocal remaining
        remaining -= 4 * ((len(raw) + 2) // 3)
        if remaining < 0:
            raise WorkspaceTransferTooLargeError(
                "Historical record snapshots exceed the bundle ceiling"
            )
        return base64.b64encode(raw).decode("ascii")

    def read(path: Path) -> bytes:
        with path.open("rb") as stream:
            return stream.read(remaining // 4 * 3 + 1)

    def companion(path: Path) -> str | None:
        try:
            return encode(read(path))
        except FileNotFoundError:
            return None

    def read_record(source: HistoricalRecordSource) -> tuple[Path, bool, str]:
        path = Path(source.locator)
        if source.harness == "codex" and path.suffix == ".jsonl" and not path.exists():
            path = path.with_suffix(".jsonl.zst")
        compressed = source.harness == "codex" and path.suffix == ".zst"
        try:
            raw = read(path)
        except OSError as exc:
            raise WorkspaceTransferConflictError(
                f"Historical record for binding {source.binding_id} cannot be read: {exc.strerror}"
            ) from exc
        encoded = encode(raw)
        _verify_record_bytes(source, raw, compressed=compressed)
        return path, compressed, encoded

    for source in sources:
        path, compressed, encoded = read_record(source)
        floor = _snapshot_fork_floor(source)
        agy = source.harness == "antigravity"
        timing = load_timings(path, allow_growth=True) if agy else None
        ledger = inputs_path(path)
        snapshots.append(
            HistoricalRecordSnapshot(
                source=source,
                record_b64=encoded,
                compressed=compressed,
                input_ledger_b64=companion(ledger) if agy else None,
                input_locations_b64=companion(input_locations_path(ledger)) if agy else None,
                timing_b64=encode(timing.model_dump_json().encode())
                if timing is not None
                else None,
                fork_floor=floor,
            )
        )
    return snapshots


def _verify_record_bytes(source: HistoricalRecordSource, raw: bytes, *, compressed: bool) -> None:
    cuts = sorted(
        (
            (source.epoch_start, source.start_anchor_digest),
            (source.handoff_end, source.handoff_anchor_digest),
            (source.complete_position, source.anchor_digest),
        )
    )
    data = BytesIO(raw)
    stream = (
        BufferedReader(zstandard.ZstdDecompressor().stream_reader(data, read_across_frames=True))
        if compressed
        else data
    )
    position = 0
    anchor = sha256(b"").hexdigest()
    try:
        with stream:
            for cut, expected in cuts:
                while position < cut:
                    line = stream.readline(min(cut - position, MAX_BLOCK_BYTES))
                    if not line.endswith(b"\n"):
                        raise WorkspaceTransferConflictError(
                            f"Historical record for binding {source.binding_id} "
                            f"cannot prove a line boundary at byte {cut}"
                        )
                    position += len(line)
                    anchor = extend_jsonl_anchor(anchor, line)
                if anchor != expected:
                    raise WorkspaceTransferConflictError(
                        f"Historical record for binding {source.binding_id} "
                        f"does not match its committed anchor at byte {cut}"
                    )
    except zstandard.ZstdError as exc:
        raise WorkspaceTransferConflictError(
            f"Historical record for binding {source.binding_id} cannot be decompressed"
        ) from exc


def _snapshot_fork_floor(source: HistoricalRecordSource) -> int | None:
    if source.clone_floor_ref is None:
        return None
    floor = read_fork_floor(Path(source.clone_floor_ref), session_id=source.session_id)
    if floor is None:
        raise WorkspaceTransferConflictError(
            f"Historical record for binding {source.binding_id} has no verified fork floor"
        )
    return floor


def stage_historical_records(
    home: Path, bundle_id: str, snapshots: Sequence[HistoricalRecordSnapshot]
) -> list[HistoricalRecordMove]:
    moves: list[HistoricalRecordMove] = []
    for snapshot in snapshots:
        source = snapshot.source
        path = historical_record_path(
            home,
            source.binding_id,
            bundle_id,
            compressed=snapshot.compressed,
        )
        _stage_snapshot(path, snapshot)
        for directory in path.parents:
            if directory == home:
                break
            fsync_parent(directory)
        moves.append(
            HistoricalRecordMove(
                source=source,
                locator=str(path),
                clone_floor_ref=str(path.with_suffix(".floor"))
                if snapshot.fork_floor is not None
                else None,
                timing_locator=str(timing_path(path))
                if source.timing_locator is not None
                else None,
                input_locator=str(inputs_path(path)) if source.input_locator is not None else None,
            )
        )
    return moves


def _stage_snapshot(path: Path, snapshot: HistoricalRecordSnapshot) -> None:
    raw = base64.b64decode(snapshot.record_b64, validate=True)
    _verify_record_bytes(snapshot.source, raw, compressed=snapshot.compressed)
    record_digest = sha256(raw).digest()
    metadata = snapshot.model_dump_json(exclude={"record_b64"}).encode()
    digest = sha256(record_digest + metadata).hexdigest()
    directory = path.parent
    directory.parent.mkdir(parents=True, exist_ok=True)
    if not directory.exists():
        with TemporaryDirectory(dir=directory.parent, prefix=".history-") as temp:
            pending = Path(temp)
            _write_snapshot(pending / path.name, snapshot, raw)
            write_bytes_atomic(pending / "snapshot.sha256", digest.encode(), sync_parent=True)
            try:
                _ = pending.rename(directory)
            except OSError:
                if not directory.is_dir():
                    raise
            else:
                return
    try:
        previous = (directory / "snapshot.sha256").read_text()
        if previous == digest:
            with path.open("rb") as existing:
                if file_digest(existing, "sha256").digest() == record_digest:
                    return
    except OSError as exc:
        raise WorkspaceTransferConflictError(
            f"Historical record copy for binding {snapshot.source.binding_id} is already staged "
            "without matching evidence"
        ) from exc
    raise WorkspaceTransferConflictError(
        f"Historical record copy for binding {snapshot.source.binding_id} is already staged "
        "with different content"
    )


def _write_snapshot(path: Path, snapshot: HistoricalRecordSnapshot, raw: bytes) -> None:
    write_bytes_atomic(path, raw, sync_parent=True)
    ledger = inputs_path(path)
    for location, content in (
        (ledger, snapshot.input_ledger_b64),
        (input_locations_path(ledger), snapshot.input_locations_b64),
    ):
        if content is not None:
            write_bytes_atomic(location, base64.b64decode(content, validate=True), sync_parent=True)
    if snapshot.timing_b64 is not None:
        timing = TimingRecord.model_validate_json(
            base64.b64decode(snapshot.timing_b64, validate=True)
        )
        stat = path.stat()
        timing = timing.model_copy(
            update={
                "device": stat.st_dev,
                "inode": stat.st_ino,
                "modified_ns": stat.st_mtime_ns,
            }
        )
        write_bytes_atomic(timing_path(path), timing.model_dump_json().encode(), sync_parent=True)
    if snapshot.fork_floor is not None:
        floor_path = path.with_suffix(".floor")
        write_fork_floor(
            floor_path, session_id=snapshot.source.session_id, floor=snapshot.fork_floor
        )
        fsync_parent(floor_path)


def publish_historical_moves(
    conn: psycopg.Connection,
    *,
    agent_id: int,
    from_machine: str,
    to_machine: str,
    moves: Sequence[HistoricalRecordMove],
) -> list[UUID]:
    if [move.source for move in moves] != historical_sources(conn, agent_id, from_machine):
        raise WorkspaceTransferConflictError("Historical record bindings changed during copy")
    for move in moves:
        binding_id = move.source.binding_id
        _ = conn.execute(
            "UPDATE runtime_record_bindings SET machine=%s, clone_floor_ref=%s, revision=revision+1 "
            "WHERE binding_id=%s",
            (to_machine, move.clone_floor_ref, binding_id),
        )
        for kind, locator in (
            ("record", move.locator),
            ("timing", move.timing_locator),
            ("input_ledger", move.input_locator),
        ):
            if locator is not None:
                _ = conn.execute(
                    "UPDATE runtime_source_watermarks SET locator=%s WHERE binding_id=%s AND source_kind=%s",
                    (locator, binding_id, kind),
                )
    return [move.source.binding_id for move in moves]
