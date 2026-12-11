import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from hashlib import file_digest, sha256
from os import O_NOFOLLOW, O_NONBLOCK, fchmod, fstat, fsync, stat_result
from os import open as open_fd
from os.path import samestat
from pathlib import Path
from shutil import copyfileobj
from stat import S_IMODE, S_ISREG
from tempfile import NamedTemporaryFile
from typing import BinaryIO
from uuid import UUID

from psycopg import Connection
from psycopg_pool import ConnectionPool

from base import paths
from base.agents.history.runtime_locators import PendingRevision, TimelinePending, anchor_digest
from base.agents.runtime_events.record_publication import copy_record_publication_facts
from base.db.rows import query_all
from base.host.atomic_io import fsync_parent
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.transcript.seam import RecordSeam, prove_record_seam
from base.lm.harness.registry import FileSessionRegistry, SessionRecord, record_from_payload
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, extend_jsonl_anchor
from ops.agent_transfer.bundle_plan import validate_relpath
from ops.agent_transfer.errors import WorkspaceTransferConflictError
from ops.agent_transfer.harness_transfer import claude_project_slug, private_claude_transfer_target
from ops.agent_transfer.history_parts import fsync_through
from ops.rpc_schemas.transfer import (
    HarnessTransferPayload,
    HistoricalRecordMove,
    RecordContinuation,
    RecordSourceCut,
    WorkspaceBundleManifest,
)

_EMPTY_ANCHOR = sha256(b"").hexdigest()


@dataclass(frozen=True, slots=True)
class _Coordinates:
    start: RecordSourceCut
    complete: RecordSourceCut
    pending: tuple[str, ...]


def active_record_move(moves: Sequence[HistoricalRecordMove]) -> HistoricalRecordMove | None:
    return next((item for item in moves if item.source.active_claude_epoch is not None), None)


def _provider_path(home: Path, record: SessionRecord, cwd: str) -> Path:
    filename = validate_relpath(f"{record.session_id}.jsonl")
    if Path(filename).name != filename:
        raise WorkspaceTransferConflictError("Active Claude session ID is not a filename")
    return home.parent / ".claude/projects" / claude_project_slug(cwd) / filename


def _staged_provider(archive: Path) -> Path:
    return archive.parent / "continuation.jsonl"


def _require_usage_settled(conn: Connection, binding: UUID) -> None:
    if (
        conn.execute(
            "SELECT 1 FROM runtime_record_usage_pending WHERE binding_id=%s LIMIT 1", (binding,)
        ).fetchone()
        is not None
    ):
        raise WorkspaceTransferConflictError(
            "Active record usage must settle before moving its source"
        )


@dataclass(frozen=True, slots=True)
class _IndexedRow:
    seq: int
    start_pos: int
    end_pos: int
    digest: str


def _verify_indexed_rows(conn: Connection, archive: Path, move: HistoricalRecordMove) -> None:
    cursor = query_all(
        conn,
        _IndexedRow,
        """
        SELECT seq,start_pos,end_pos,encode(anchor_digest,'hex') AS digest
        FROM agent_runtime_events WHERE binding_id=%s AND NOT record_body_unavailable
        ORDER BY start_pos,seq
        """,
        (move.source.binding_id,),
    )
    with archive.open("rb") as stream:
        for location in cursor:
            seq, start, end, digest = (
                location.seq,
                location.start_pos,
                location.end_pos,
                location.digest,
            )
            if not 0 <= start < end <= move.source.complete_position:
                raise WorkspaceTransferConflictError(
                    f"Indexed active record row {seq} is out of bounds"
                )
            _ = stream.seek(start)
            if end - start > MAX_BLOCK_BYTES:
                raise WorkspaceTransferConflictError(
                    f"Indexed active record row {seq} is too large"
                )
            row = _json_row(stream.read(end - start))
            if row is None or anchor_digest(row) != digest:
                raise WorkspaceTransferConflictError(
                    f"Indexed active record row {seq} fails its digest"
                )


def _json_row(raw: bytes) -> Mapping[str, object] | None:
    try:
        row = object_of(json.loads, raw)
    except ValueError:
        return None
    return row if is_object_dict(row) else None


def _read_pending(move: HistoricalRecordMove) -> tuple[TimelinePending, ...]:
    refs = move.source.pending_refs
    if any(not TimelinePending.is_ref(ref) for ref in refs):
        raise WorkspaceTransferConflictError(
            "Active binding has an unsupported pending record reference"
        )
    return tuple(TimelinePending.parse(ref) for ref in refs)


def _requested_rows(pending: Sequence[TimelinePending]) -> dict[int, str]:
    offsets = {row.start: row.digest for row in pending}
    offsets.update({row.following.start: row.following.digest for row in pending if row.following})
    return offsets


def _pin(path: Path, positions: set[int]) -> dict[int, RecordSourceCut]:
    cuts = {0: RecordSourceCut(position=0, ordinal=0, anchor_digest=_EMPTY_ANCHOR)}
    at, ordinal, anchor = 0, 0, _EMPTY_ANCHOR
    with path.open("rb") as stream:
        for wanted in sorted(positions):
            while at < wanted:
                line = stream.readline(min(wanted - at, MAX_BLOCK_BYTES))
                if not line.endswith(b"\n"):
                    raise WorkspaceTransferConflictError(
                        "Candidate record cut is not a line boundary"
                    )
                at, ordinal, anchor = at + len(line), ordinal + 1, extend_jsonl_anchor(anchor, line)
            cuts[wanted] = RecordSourceCut(position=at, ordinal=ordinal, anchor_digest=anchor)
    return cuts


def _coordinates(path: Path, seam: int, pending: Sequence[TimelinePending]) -> _Coordinates:
    start = min((ref.start for ref in pending), default=seam)
    start = min(start, seam)
    cuts = _pin(path, {start, seam})
    return _Coordinates(cuts[start], cuts[seam], tuple(ref.ref() for ref in pending))


def _relocate(
    source: BinaryIO,
    write: Callable[[bytes], int],
    *,
    committed: int,
    pending: Sequence[TimelinePending],
    old_cwd: str,
    new_cwd: str,
) -> tuple[int, dict[int, PendingRevision]]:
    requested = _requested_rows(pending)
    old, new = old_cwd.encode(), new_cwd.encode()
    old_at, new_at = 0, 0
    seam = 0 if committed == 0 else None
    moved: dict[int, PendingRevision] = {}
    while raw := source.readline(MAX_BLOCK_BYTES + 1):
        if len(raw) > MAX_BLOCK_BYTES:
            raise WorkspaceTransferConflictError("Active Claude row exceeds the record read limit")
        rewritten = raw.replace(old, new)
        _ = write(rewritten)
        if old_at in requested and requested[old_at] == sha256(raw).hexdigest():
            moved[old_at] = PendingRevision(
                new_at, new_at + len(rewritten), sha256(rewritten).hexdigest()
            )
        old_at, new_at = old_at + len(raw), new_at + len(rewritten)
        if old_at == committed:
            seam = new_at
    if seam is None:
        raise WorkspaceTransferConflictError(
            "Active Claude record does not reach its committed seam"
        )
    return seam, moved


def _mapped_rows(
    pending: Sequence[TimelinePending], mapped: Mapping[int, PendingRevision]
) -> tuple[TimelinePending, ...]:
    def locate(_digest: str, offset: int) -> PendingRevision:
        try:
            return mapped[offset]
        except KeyError as exc:
            raise WorkspaceTransferConflictError(
                "A pending record row is missing from the continuation"
            ) from exc

    return tuple(ref.relocate(locate) for ref in pending)


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _normal_continuation(
    home: Path,
    agent: int,
    archive: Path,
    move: HistoricalRecordMove,
    payload: HarnessTransferPayload,
    pending: Sequence[TimelinePending],
) -> tuple[Path, _Coordinates, str, int]:
    session = record_from_payload(payload.session_record, source="active Claude transfer")
    if session.agent_id != agent or session.session_id != move.source.session_id or not session.cwd:
        raise WorkspaceTransferConflictError(
            "Active Claude provider registry does not match the binding"
        )
    workspace = str(paths.workspace_path(home, agent))
    cached = _staged_provider(archive)
    with (
        archive.open("rb") as source,
        NamedTemporaryFile(dir=archive.parent, delete_on_close=False) as dest,
    ):
        seam, moved = _relocate(
            source,
            dest.write,
            committed=move.source.complete_position,
            pending=pending,
            old_cwd=session.cwd,
            new_cwd=workspace,
        )
        dest.flush()
        fsync(dest.fileno())
        _ = Path(dest.name).replace(cached)
        fsync_parent(cached)
    target = _provider_path(home, session, workspace)
    digest = _digest(cached)
    return (
        target,
        _coordinates(cached, seam, _mapped_rows(pending, moved)),
        digest,
        session.generation,
    )


def _record_cwd(path: Path, agent: int, committed: int) -> str:
    workspace_suffix = f"/workspaces/{agent}"
    with path.open("rb") as stream:
        while stream.tell() < committed:
            raw = stream.readline(MAX_BLOCK_BYTES + 1)
            if not raw or len(raw) > MAX_BLOCK_BYTES:
                break
            row = _json_row(raw)
            cwd = row.get("cwd") if row is not None else None
            if isinstance(cwd, str) and cwd.startswith("/") and cwd.endswith(workspace_suffix):
                return cwd
    raise WorkspaceTransferConflictError(
        "The original Claude workspace was not identified in its record"
    )


def _seam_rows(seam: RecordSeam, pending: Sequence[TimelinePending]) -> dict[int, PendingRevision]:
    result: dict[int, PendingRevision] = {}
    required = _requested_rows(pending)
    for old, target in seam.mapped_rows:
        if required.get(old.start) == old.digest:
            result[old.start] = PendingRevision(target.start, target.end, target.digest)
    return result


def _repair_continuation(
    home: Path,
    agent: int,
    archive: Path,
    move: HistoricalRecordMove,
    pending: Sequence[TimelinePending],
) -> tuple[Path, _Coordinates, int, tuple[int, int, int, int, int]]:
    session = FileSessionRegistry(paths.harness_sessions_dir(home=home)).load(
        agent, harness="claude_code"
    )
    if session is None or session.session_id != move.source.session_id:
        raise WorkspaceTransferConflictError(
            "Current Claude provider registry does not match the old binding"
        )
    target = _provider_path(home, session, session.cwd)
    try:
        stamp = _file_stamp(target)
        seam = prove_record_seam(
            archive,
            target,
            committed_end=move.source.complete_position,
            old_cwd=_record_cwd(archive, agent, move.source.complete_position),
            new_cwd=session.cwd,
            required_digests=set(_requested_rows(pending).values()),
        )
        moved = _mapped_rows(pending, _seam_rows(seam, pending))
        coordinates = _coordinates(target, seam.new_end, moved)
        if _file_stamp(target) != stamp:
            raise WorkspaceTransferConflictError("Current Claude record changed during proof")
        return target, coordinates, session.generation, stamp
    except (OSError, ValueError) as exc:
        raise WorkspaceTransferConflictError(
            f"Cannot prove active Claude continuation: {exc}"
        ) from exc


def _file_stamp(path: Path) -> tuple[int, int, int, int, int]:
    stamp = path.stat()
    return stamp.st_dev, stamp.st_ino, stamp.st_size, stamp.st_mtime_ns, stamp.st_ctime_ns


def prepare_record_continuation(
    conn: Connection,
    home: Path,
    agent: int,
    move: HistoricalRecordMove,
    payload: HarnessTransferPayload | None,
) -> HistoricalRecordMove:
    _require_usage_settled(conn, move.source.binding_id)
    archive = Path(move.locator)
    _verify_indexed_rows(conn, archive, move)
    pending = _read_pending(move)
    if payload is None:
        target, cuts, generation, stamp = _repair_continuation(home, agent, archive, move, pending)
        digest = None
    else:
        target, cuts, digest, generation = _normal_continuation(
            home, agent, archive, move, payload, pending
        )
        stamp = None
    row = conn.execute("SELECT gen_random_uuid()").fetchone()
    if row is None or not isinstance(row[0], UUID):
        raise RuntimeError("Could not allocate the active record binding")
    continuation = RecordContinuation(
        locator=str(target),
        new_binding=row[0],
        start=cuts.start,
        complete=cuts.complete,
        pending_refs=cuts.pending,
        live_sha256=digest,
        file_stamp=stamp,
        process_generation=generation,
    )
    return move.model_copy(update={"continuation": continuation})


def _live_stage_path(target: Path, transfer_id: str) -> Path:
    return target.with_name(f".{target.name}.transfer-{transfer_id}")


def _require_digest(path: Path, expected: str) -> None:
    if path.is_symlink() or not path.is_file() or _digest(path) != expected:
        raise WorkspaceTransferConflictError(
            "Staged active Claude transcript is missing or changed"
        )


def install_record_continuation(
    move: HistoricalRecordMove, transfer_id: str, *, provider_home: Path
) -> None:
    continuation = move.continuation
    if continuation is None or continuation.live_sha256 is None:
        return
    target = _private_live_target(continuation, provider_home)
    if not target.exists():
        source = _staged_provider(Path(move.locator))
        _install_live_file(source, target, transfer_id, continuation.live_sha256)
    _sync_live_target(target, continuation.live_sha256, provider_home, transfer_id)


def _private_live_target(continuation: RecordContinuation, provider_home: Path) -> Path:
    target = Path(continuation.locator)
    try:
        relative = target.relative_to(provider_home / ".claude")
        _, slug, _ = relative.parts
        target = private_claude_transfer_target(provider_home, slug, relative.as_posix())
    except (RuntimeError, ValueError) as exc:
        raise WorkspaceTransferConflictError(
            f"Cannot prepare private Claude storage: {exc}"
        ) from exc
    if target.is_symlink():
        raise WorkspaceTransferConflictError("Active Claude transcript is a symlink")
    return target


def _install_live_file(source: Path, target: Path, transfer_id: str, expected: str) -> None:
    _require_digest(source, expected)
    stage = _live_stage_path(target, transfer_id)
    with (
        source.open("rb") as original,
        NamedTemporaryFile(dir=target.parent, delete_on_close=False) as dest,
    ):
        copyfileobj(original, dest)
        dest.flush()
        fsync(dest.fileno())
        _ = Path(dest.name).replace(stage)
    fsync_parent(stage)
    with suppress(FileExistsError):
        target.hardlink_to(stage)


def finish_record_continuation(move: HistoricalRecordMove, transfer_id: str) -> None:
    if move.continuation is not None and move.continuation.live_sha256 is not None:
        _live_stage_path(Path(move.continuation.locator), transfer_id).unlink(missing_ok=True)


def discard_record_stage(home: Path, manifest: WorkspaceBundleManifest) -> None:
    live = {
        item.source.session_id
        for item in manifest.historical_records
        if item.source.active_claude_epoch is not None
    }
    for payload in manifest.harness_transfers:
        if payload.history_only or payload.harness != "claude_code":
            continue
        session = record_from_payload(
            payload.session_record, source="active Claude transfer cleanup"
        )
        if session.session_id not in live:
            continue
        cwd = str(paths.workspace_path(home, manifest.agent_id))
        target = _provider_path(home, session, cwd)
        project = target.parent
        if any(
            directory.is_symlink() for directory in (project.parent.parent, project.parent, project)
        ):
            continue
        stage = _live_stage_path(target, manifest.transfer_id)
        if stage.exists():
            if target.exists() and target.samefile(stage):
                target.unlink()
            stage.unlink()
            fsync_parent(stage)


def verify_record_continuation(
    move: HistoricalRecordMove | None, provider_home: Path, transfer_id: str
) -> None:
    continuation = move.continuation if move is not None else None
    if continuation is not None and continuation.live_sha256 is not None:
        path = _private_live_target(continuation, provider_home)
        _sync_live_target(path, continuation.live_sha256, provider_home, transfer_id)


def _open_live_file(path: str, flags: int) -> int:
    return open_fd(path, flags | O_NOFOLLOW | O_NONBLOCK)


def _owned_live_links(info: stat_result, stage: Path) -> bool:
    if info.st_nlink == 1:
        return True
    if info.st_nlink != 2:
        return False
    try:
        return samestat(info, stage.lstat())
    except FileNotFoundError:
        return False


def _sync_live_target(path: Path, expected: str, provider_home: Path, transfer_id: str) -> None:
    with open(path, "rb", opener=_open_live_file) as record:
        fd = record.fileno()
        info = fstat(fd)
        if not S_ISREG(info.st_mode) or info.st_uid != path.parent.stat().st_uid:
            raise WorkspaceTransferConflictError("Active Claude transcript is not an owned file")
        if file_digest(record, "sha256").hexdigest() != expected:
            raise WorkspaceTransferConflictError(
                "Staged active Claude transcript is missing or changed"
            )
        info = fstat(fd)
        if not samestat(info, path.lstat()) or not _owned_live_links(
            info, _live_stage_path(path, transfer_id)
        ):
            raise WorkspaceTransferConflictError("Active Claude transcript has unrecognized links")
        if S_IMODE(info.st_mode) != 0o600:
            fchmod(fd, 0o600)
        fsync(fd)
    fsync_through(path, provider_home)


def publish_record_continuation(
    conn: Connection, agent: int, move: HistoricalRecordMove, target: str
) -> None:
    source = move.source
    continuation = move.continuation
    if continuation is None or source.active_claude_epoch is None:
        raise WorkspaceTransferConflictError("Active record move has no verified continuation")
    _require_usage_settled(conn, source.binding_id)
    if continuation.file_stamp is not None and (
        _file_stamp(Path(continuation.locator)) != continuation.file_stamp
    ):
        raise WorkspaceTransferConflictError("Active Claude continuation changed after staging")
    _ = conn.execute(
        """
        INSERT INTO runtime_record_bindings
            (binding_id,agent_id,epoch,session_id,harness,machine,placement_revision,
             process_generation,state,interest,next_check_at)
        VALUES (%s,%s,%s,%s,'claude_code',%s,%s,%s,'active',true,statement_timestamp())
        """,
        (
            continuation.new_binding,
            agent,
            source.active_claude_epoch,
            source.session_id,
            target,
            source.placement_revision,
            continuation.process_generation,
        ),
    )
    start, end = continuation.start, continuation.complete
    _ = conn.execute(
        """
        INSERT INTO runtime_source_watermarks
            (binding_id,source_kind,source_identity,locator,record_revision,epoch_start,
             legacy_settled_cut,handoff_end,complete_position,ordinal,anchor_digest,
             pending_refs,settled_keys,start_anchor_digest,handoff_anchor_digest)
        VALUES (%s,'record',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (
            continuation.new_binding,
            f"claude_code:{source.session_id}",
            continuation.locator,
            source.session_id,
            start.position,
            start.position,
            end.position,
            end.position,
            end.ordinal,
            end.anchor_digest,
            list(continuation.pending_refs),
            list(source.settled_keys),
            start.anchor_digest,
            end.anchor_digest,
        ),
    )

    statement, params = copy_record_publication_facts(
        source.binding_id,
        continuation.new_binding,
        old_end=source.complete_position,
        new_floor=start.position,
        new_end=end.position,
        new_anchor=end.anchor_digest,
    )
    if conn.execute(statement, params).fetchone() != (True,):
        raise WorkspaceTransferConflictError("The old publication gate is beyond the archive cut")


def prepare_current_record(
    pool: ConnectionPool,
    home: Path,
    agent: int,
    moves: list[HistoricalRecordMove],
    harnesses: list[HarnessTransferPayload] | None,
) -> list[HistoricalRecordMove]:
    active = active_record_move(moves)
    if active is None:
        return moves
    payload = None
    if harnesses is not None:
        payload = next(
            (item for item in harnesses if item.harness == "claude_code" and not item.history_only),
            None,
        )
        if payload is None:
            raise WorkspaceTransferConflictError(
                "Active record transfer has no matching provider session"
            )
    with pool.connection() as conn:
        updated = prepare_record_continuation(conn, home, agent, active, payload)
    return [updated if item is active else item for item in moves]
