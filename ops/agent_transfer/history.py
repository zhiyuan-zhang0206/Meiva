from __future__ import annotations

from collections.abc import Sequence
from hashlib import file_digest, sha256
from io import BufferedReader
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO
from uuid import UUID

import psycopg
import zstandard

from base.agents.history.transcript_timeline.record.fork_floor import (
    read_fork_floor,
    write_fork_floor,
)
from base.db.rows import query_all
from base.host.atomic_io import fsync_parent, write_bytes_atomic
from base.lm.harness.antigravity.timing_store import TimingRecord, timing_path
from base.lm.harness.antigravity.transcript.input_store import input_locations_path, inputs_path
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, extend_jsonl_anchor
from base.paths import historical_record_path
from ops.agent_transfer.active_record import (
    active_record_move,
    publish_record_continuation,
    verify_record_continuation,
)
from ops.agent_transfer.errors import (
    WorkspaceTransferConflictError,
    WorkspaceTransferTooLargeError,
)
from ops.agent_transfer.history_parts import (
    FetchHistoryPart,
    describe_history_file,
    export_history_part,
    receive_history_file,
)
from ops.rpc_schemas.transfer import (
    HISTORY_TRANSFER_BYTES,
    HistoricalFile,
    HistoricalRecordMove,
    HistoricalRecordSnapshot,
    HistoricalRecordSource,
    HistoryFileKind,
    HistoryPartRequest,
    WorkspaceBundleManifest,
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
               w.range_end,w.end_anchor_digest,b.placement_revision,b.process_generation,
               w.pending_refs,w.settled_keys,
               CASE WHEN e.ended_at IS NULL AND b.state='active' THEN b.epoch END AS active_claude_epoch,
               t.locator AS timing_locator,i.locator AS input_locator
        FROM runtime_record_bindings b
        JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
        JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record'
        LEFT JOIN runtime_source_watermarks t ON t.binding_id=b.binding_id AND t.source_kind='timing'
        LEFT JOIN runtime_source_watermarks i ON i.binding_id=b.binding_id AND i.source_kind='input_ledger'
        WHERE b.agent_id=%s AND b.machine=%s AND w.seal_id IS NOT NULL
          AND (b.state='sealed' OR (b.state='active' AND (
               e.ended_at IS NOT NULL OR (b.harness='claude_code' AND e.ended_at IS NULL
                   AND w.range_end IS NULL
                   AND NOT EXISTS (
                       SELECT 1 FROM runtime_source_watermarks extra
                       WHERE extra.binding_id=b.binding_id AND extra.source_kind<>'record'
                   ))
          )))
        ORDER BY b.binding_id
        """,
        (agent_id, machine),
    )


def _source_record(source: HistoricalRecordSource) -> Path:
    path = Path(source.locator)
    if source.harness == "codex" and path.suffix == ".jsonl" and not path.exists():
        return path.with_suffix(".jsonl.zst")
    return path


def _source_files(source: HistoricalRecordSource) -> dict[HistoryFileKind, Path]:
    path = _source_record(source)
    files: dict[HistoryFileKind, Path] = {"record": path}
    if source.harness == "antigravity":
        ledger = (
            Path(source.input_locator) if source.input_locator is not None else inputs_path(path)
        )
        timing = (
            Path(source.timing_locator) if source.timing_locator is not None else timing_path(path)
        )
        sidecars: dict[HistoryFileKind, Path] = {
            "timing": timing,
            "input_ledger": ledger,
            "input_locations": input_locations_path(ledger),
        }
        required = {"timing": source.timing_locator, "input_ledger": source.input_locator}
        for kind, sidecar in sidecars.items():
            if sidecar.is_file() or required.get(kind) is not None:
                files[kind] = sidecar
    return files


def _collect_snapshot(source: HistoricalRecordSource) -> HistoricalRecordSnapshot:
    paths = _source_files(source)
    record = paths["record"]
    compressed = source.harness == "codex" and record.suffix == ".zst"
    try:
        _verify_record_file(source, record, compressed=compressed)
        files: dict[HistoryFileKind, HistoricalFile] = {
            kind: describe_history_file(path) for kind, path in paths.items()
        }
    except OSError as exc:
        raise WorkspaceTransferConflictError(
            f"Historical record for binding {source.binding_id} cannot be read: {exc.strerror}"
        ) from exc
    return HistoricalRecordSnapshot(
        source=source,
        files=files,
        compressed=compressed,
        fork_floor=_snapshot_fork_floor(source),
    )


def collect_historical_records(
    sources: Sequence[HistoricalRecordSource],
) -> list[HistoricalRecordSnapshot]:
    snapshots: list[HistoricalRecordSnapshot] = []
    total = 0
    for source in sources:
        snapshot = _collect_snapshot(source)
        total += sum(file.size for file in snapshot.files.values())
        _check_history_limit(total)
        snapshots.append(snapshot)
    return snapshots


def _check_history_limit(total: int) -> None:
    if total > HISTORY_TRANSFER_BYTES:
        raise WorkspaceTransferTooLargeError(
            f"Indexed history is {total} bytes, over the {HISTORY_TRANSFER_BYTES}-byte copy limit"
        )


def read_historical_part(
    sources: Sequence[HistoricalRecordSource], request: HistoryPartRequest
) -> bytes:
    source = next((source for source in sources if source.binding_id == request.binding_id), None)
    path = _source_files(source).get(request.kind) if source is not None else None
    if path is None:
        raise WorkspaceTransferConflictError("Historical file no longer belongs to the source")
    try:
        return export_history_part(path, request)
    except OSError as exc:
        raise WorkspaceTransferConflictError("Historical file is no longer readable") from exc


def _verify_record_file(source: HistoricalRecordSource, path: Path, *, compressed: bool) -> None:
    with path.open("rb") as raw:
        if compressed:
            reader = zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True)
            with BufferedReader(reader) as stream:
                _verify_record_stream(source, stream)
        else:
            _verify_record_stream(source, raw)


def _verify_record_stream(source: HistoricalRecordSource, stream: BinaryIO) -> None:
    cuts = [
        (source.epoch_start, source.start_anchor_digest),
        (source.handoff_end, source.handoff_anchor_digest),
        (source.complete_position, source.anchor_digest),
    ]
    if source.range_end is not None and source.end_anchor_digest is not None:
        cuts.append((source.range_end, source.end_anchor_digest))
    position = 0
    anchor = sha256(b"").hexdigest()
    try:
        for cut, expected in sorted(cuts):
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
    home: Path,
    bundle_id: str,
    snapshots: Sequence[HistoricalRecordSnapshot],
    fetch: FetchHistoryPart | None,
) -> list[HistoricalRecordMove]:
    _check_history_limit(sum(file.size for item in snapshots for file in item.files.values()))
    moves: list[HistoricalRecordMove] = []
    for snapshot in snapshots:
        source = snapshot.source
        path = historical_record_path(
            home,
            source.binding_id,
            bundle_id,
            compressed=snapshot.compressed,
        )
        _stage_snapshot(path, snapshot, fetch)
        for directory in path.parents:
            if directory == home:
                break
            fsync_parent(directory)
        moves.append(
            HistoricalRecordMove(
                source=source,
                locator=str(path),
                record_sha256=snapshot.files["record"].sha256,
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


def verify_staged_history(
    home: Path, manifest: WorkspaceBundleManifest | None, moves: list[HistoricalRecordMove]
) -> None:
    if manifest is None:
        raise WorkspaceTransferConflictError("Previously staged manifest is missing")
    _ = stage_historical_records(home, manifest.transfer_id, manifest.historical_records, None)
    verify_record_continuation(active_record_move(moves))


def _copy_paths(path: Path) -> dict[HistoryFileKind, Path]:
    ledger = inputs_path(path)
    return {
        "record": path,
        "timing": path.parent / "timing-source.json",
        "input_ledger": ledger,
        "input_locations": input_locations_path(ledger),
    }


def _stage_snapshot(
    path: Path, snapshot: HistoricalRecordSnapshot, fetch: FetchHistoryPart | None
) -> None:
    digest = sha256(snapshot.model_dump_json().encode()).hexdigest()
    directory = path.parent
    if not directory.exists():
        if fetch is None:
            raise WorkspaceTransferConflictError("Previously staged history is missing")
        directory.parent.mkdir(parents=True, exist_ok=True)
        _fetch_snapshot(path, snapshot, fetch, digest)
    _require_existing_snapshot(path, snapshot, digest)


def _fetch_snapshot(
    path: Path, snapshot: HistoricalRecordSnapshot, fetch: FetchHistoryPart, digest: str
) -> None:
    directory = path.parent
    partial = directory.parent / (".partial-" + digest)
    partial.mkdir(mode=0o700, exist_ok=True)
    staged_paths = _copy_paths(partial / path.name)
    for kind, file in snapshot.files.items():
        receive_history_file(staged_paths[kind], snapshot.source.binding_id, kind, file, fetch)
    record = staged_paths["record"]
    _verify_record_file(snapshot.source, record, compressed=snapshot.compressed)
    with TemporaryDirectory(dir=directory.parent, prefix=".history-") as temp:
        pending = Path(temp)
        target_paths = _copy_paths(pending / path.name)
        for kind in snapshot.files:
            target_paths[kind].hardlink_to(staged_paths[kind])
        _write_metadata(target_paths["record"], snapshot)
        write_bytes_atomic(pending / "snapshot.sha256", digest.encode(), sync_parent=True)
        try:
            _ = pending.rename(directory)
        except OSError:
            if not directory.is_dir():
                raise
    for kind in snapshot.files:
        staged_paths[kind].unlink()
    partial.rmdir()


def _require_existing_snapshot(path: Path, snapshot: HistoricalRecordSnapshot, digest: str) -> None:
    try:
        if (path.parent / "snapshot.sha256").read_text() == digest:
            paths = _copy_paths(path)
            if _derived_metadata_matches(path, snapshot) and all(
                _readonly_sha(paths[kind], file.sha256) for kind, file in snapshot.files.items()
            ):
                return
    except (OSError, ValueError) as exc:
        raise WorkspaceTransferConflictError(
            f"Historical record copy for binding {snapshot.source.binding_id} is already staged "
            "without matching evidence"
        ) from exc
    raise WorkspaceTransferConflictError(
        f"Historical record copy for binding {snapshot.source.binding_id} is already staged "
        "with different content or metadata"
    )


def _readonly_sha(path: Path, expected: str) -> bool:
    if not _readonly_file(path):
        return False
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest() == expected


def _readonly_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o222 == 0


def _derived_timing(path: Path) -> bytes:
    timing = TimingRecord.model_validate_json((path.parent / "timing-source.json").read_bytes())
    stat = path.stat()
    return (
        timing.model_copy(
            update={"device": stat.st_dev, "inode": stat.st_ino, "modified_ns": stat.st_mtime_ns}
        )
        .model_dump_json()
        .encode()
    )


def _derived_metadata_matches(path: Path, snapshot: HistoricalRecordSnapshot) -> bool:
    if "timing" in snapshot.files:
        timing = timing_path(path)
        if not _readonly_file(timing) or timing.read_bytes() != _derived_timing(path):
            return False
    if snapshot.fork_floor is None:
        return True
    floor = path.with_suffix(".floor")
    return (
        _readonly_file(floor)
        and read_fork_floor(floor, session_id=snapshot.source.session_id) == snapshot.fork_floor
    )


def _write_metadata(path: Path, snapshot: HistoricalRecordSnapshot) -> None:
    for kind, file in _copy_paths(path).items():
        if kind in snapshot.files:
            file.chmod(0o400)
    if "timing" in snapshot.files:
        timing = timing_path(path)
        write_bytes_atomic(timing, _derived_timing(path), sync_parent=True)
        timing.chmod(0o400)
    if snapshot.fork_floor is not None:
        floor_path = path.with_suffix(".floor")
        write_fork_floor(
            floor_path, session_id=snapshot.source.session_id, floor=snapshot.fork_floor
        )
        floor_path.chmod(0o400)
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
            "UPDATE runtime_record_bindings SET machine=%s, clone_floor_ref=%s, revision=revision+1, "
            "state='sealed',interest=false WHERE binding_id=%s",
            (to_machine, move.clone_floor_ref, binding_id),
        )
        _ = conn.execute(
            """
            UPDATE runtime_source_watermarks
               SET locator=%s, source_identity=%s,
                   range_end=COALESCE(range_end,GREATEST(complete_position,handoff_end)),
                   end_anchor_digest=COALESCE(end_anchor_digest,
                       CASE WHEN complete_position>=handoff_end THEN anchor_digest ELSE handoff_anchor_digest END)
             WHERE binding_id=%s AND source_kind='record'
            """,
            (move.locator, f"archive:{move.record_sha256}", binding_id),
        )
        for kind, locator in (
            ("timing", move.timing_locator),
            ("input_ledger", move.input_locator),
        ):
            if locator is not None:
                _ = conn.execute(
                    "UPDATE runtime_source_watermarks SET locator=%s WHERE binding_id=%s AND source_kind=%s",
                    (locator, binding_id, kind),
                )
        if move.source.active_claude_epoch is not None:
            publish_record_continuation(conn, agent_id, move, to_machine)
    return [move.source.binding_id for move in moves]
