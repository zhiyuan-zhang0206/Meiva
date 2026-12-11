import json
import shutil
from dataclasses import dataclass, replace
from hashlib import file_digest
from os import fsync
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO, Protocol
from uuid import UUID

from psycopg import AsyncConnection

from base.agents.history.runtime_locators import anchor_digest
from base.agents.history.transcript_timeline.record.fork_floor import (
    read_fork_floor,
    write_fork_floor,
)
from base.agents.runtime_events.record_publication import copy_record_publication_facts
from base.db.rows import aquery_all
from base.host.atomic_io import fsync_parent
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.transcript.seam import LocatedRow, RecordSeam, prove_record_seam
from base.paths import historical_record_path
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    SourceCut,
    SourceStamp,
    pin_cuts,
    probe,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    PendingRevision,
    TimelinePending,
)


class SealedBinding(Protocol):
    @property
    def binding_id(self) -> UUID: ...
    @property
    def epoch(self) -> int: ...
    @property
    def session_id(self) -> str: ...
    @property
    def pending_refs(self) -> list[str]: ...
    @property
    def epoch_start(self) -> int: ...
    @property
    def start_anchor_digest(self) -> str: ...
    @property
    def handoff_end(self) -> int: ...
    @property
    def handoff_anchor_digest(self) -> str: ...
    @property
    def complete_position(self) -> int: ...
    @property
    def anchor_digest(self) -> str: ...
    @property
    def clone_floor_ref(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class Evidence:
    path: Path
    sha256: str
    cwd: str
    old_end: int | None


@dataclass(frozen=True, slots=True)
class IndexedRow:
    seq: int
    kind: str
    start_pos: int
    end_pos: int
    anchor_digest: str
    pickup_seq: int | None
    inbound_id: int | None


@dataclass(frozen=True, slots=True)
class SplitProof:
    evidence: str
    evidence_stamp: SourceStamp
    sha256: str
    archived: str
    archived_floor: int | None
    seam: RecordSeam
    archive_cut: SourceCut
    target_start: SourceCut
    target_cut: SourceCut
    pending_refs: tuple[str, ...]
    indexed_rows_checked: int
    last_indexed_seq: int | None
    unavailable: tuple[IndexedRow, ...]


def _sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


async def _indexed_rows(conn: AsyncConnection, binding: UUID) -> list[IndexedRow]:
    return await aquery_all(
        conn,
        IndexedRow,
        """
        SELECT e.seq,e.kind,e.start_pos,e.end_pos,encode(e.anchor_digest,'hex') AS anchor_digest,
               linked.pickup_seq,linked.inbound_id
          FROM agent_runtime_events e
          LEFT JOIN LATERAL (
            SELECT p.seq AS pickup_seq,i.id AS inbound_id
              FROM runtime_source_facts f
              JOIN agent_runtime_events p
                ON p.agent_id=e.agent_id AND p.seq=CASE
                    WHEN f.fact_key ~ '^timeline-pickup-input:[0-9]{19}:[0-9]+$'
                    THEN split_part(f.fact_key,':',2)::bigint END
              JOIN inbound_messages i ON (i.agent_id,i.id)=(p.agent_id,p.fact_ref)
             WHERE e.kind='input' AND f.binding_id=e.binding_id AND f.source_kind='record'
               AND f.source_offset=e.start_pos AND starts_with(f.fact_key,'timeline-pickup-input:')
               AND p.kind='input_ack' AND p.epoch=e.epoch AND p.context_id=e.context_id
               AND f.content_digest=encode(p.semantic_digest,'hex')
               AND i.kind='chat'
             ORDER BY p.seq LIMIT 1
          ) linked ON true
         WHERE e.binding_id=%s AND NOT e.record_body_unavailable AND e.start_pos IS NOT NULL
           AND e.end_pos IS NOT NULL AND e.anchor_digest IS NOT NULL
         ORDER BY e.seq
        """,
        (binding,),
    )


def _unavailable_rows(path: Path, rows: list[IndexedRow], old_end: int) -> tuple[IndexedRow, ...]:
    unavailable: list[IndexedRow] = []
    with path.open("rb") as stream:
        for row in rows:
            if not _proves_row(stream, row, old_end):
                unavailable.append(row)
    return tuple(unavailable)


def _proves_row(stream: BinaryIO, row: IndexedRow, old_end: int) -> bool:
    if not 0 <= row.start_pos < row.end_pos <= old_end:
        return False
    _ = stream.seek(row.start_pos)
    try:
        value = object_of(json.loads, stream.read(row.end_pos - row.start_pos))
    except ValueError:
        return False
    return is_object_dict(value) and anchor_digest(value) == row.anchor_digest


def _pending_rows(refs: list[str]) -> list[TimelinePending]:
    if any(not TimelinePending.is_ref(ref) for ref in refs):
        raise ValueError("The old binding has pending facts without a supported record-row locator")
    return [TimelinePending.parse(ref) for ref in refs]


def _mapped_row(seam: RecordSeam, digest: str, offset: int) -> LocatedRow:
    pairs = [(old, new) for old, new in seam.mapped_rows if old.digest == digest]
    at_offset = [new for old, new in pairs if old.start == offset]
    if len(at_offset) == 1:
        return at_offset[0]
    if len(pairs) == 1:
        return pairs[0][1]
    raise ValueError("A pending row cannot be uniquely proved on both sides of the seam")


def _move_pending(seam: RecordSeam, pending: TimelinePending) -> TimelinePending:
    row = _mapped_row(seam, pending.digest, pending.start)
    following = None
    if pending.following is not None:
        revision = _mapped_row(seam, pending.following.digest, pending.following.start)
        following = PendingRevision(revision.start, revision.end, revision.digest)
    return replace(pending, start=row.start, end=row.end, digest=row.digest, following=following)


async def _require_end_witness(
    conn: AsyncConnection, binding_id: UUID, witness: LocatedRow
) -> None:
    row = await (
        await conn.execute(
            """
            SELECT 1 FROM runtime_source_facts
             WHERE binding_id=%s AND source_kind='record'
               AND source_offset=%s AND content_digest=%s AND NOT retired_record_witness
             LIMIT 1
            """,
            (binding_id, witness.start, witness.digest),
        )
    ).fetchone()
    if row is None:
        raise ValueError("A shortened archive cut needs a committed row witness at the seam")


def _old_cuts(
    evidence: Path, old_end: int, binding: SealedBinding, budget: ReadBudget
) -> SourceCut:
    cuts = pin_cuts(evidence, {binding.epoch_start, binding.handoff_end, old_end}, budget)
    expected = [
        (binding.epoch_start, binding.start_anchor_digest),
        (binding.handoff_end, binding.handoff_anchor_digest),
    ]
    if old_end == binding.complete_position:
        expected.append((old_end, binding.anchor_digest))
    if any(cuts[position].anchor_digest != anchor for position, anchor in expected):
        raise ValueError("Original evidence disagrees with the committed anchor chain")
    return cuts[old_end]


async def require_no_pending_usage(conn: AsyncConnection, binding_id: UUID) -> None:
    pending = await (
        await conn.execute(
            "SELECT 1 FROM runtime_record_usage_pending WHERE binding_id=%s LIMIT 1", (binding_id,)
        )
    ).fetchone()
    if pending is not None:
        raise ValueError("The old binding has pending usage that needs recovery before a split")


async def _prove_seam(
    conn: AsyncConnection,
    binding: SealedBinding,
    evidence: Evidence,
    current: Path,
    new_cwd: str,
    pending: list[TimelinePending],
) -> RecordSeam:
    old_end = binding.complete_position if evidence.old_end is None else evidence.old_end
    if not binding.handoff_end <= old_end <= binding.complete_position:
        raise ValueError(
            "The archive cut must cover the handoff and stay within the committed range"
        )
    digests = {row.digest for row in pending}
    digests.update(row.following.digest for row in pending if row.following is not None)
    seam = prove_record_seam(
        evidence.path,
        current,
        committed_end=old_end,
        old_cwd=evidence.cwd,
        new_cwd=new_cwd,
        required_digests=digests,
    )
    if old_end < binding.complete_position:
        await _require_end_witness(conn, binding.binding_id, seam.old_witness)
    return seam


async def prove_split(
    conn: AsyncConnection,
    binding: SealedBinding,
    evidence: Evidence,
    *,
    current: Path,
    new_cwd: str,
    home: Path,
    budget: ReadBudget,
) -> SplitProof:
    await require_no_pending_usage(conn, binding.binding_id)
    stamp = probe(evidence.path)
    if stamp is None or _sha256(evidence.path) != evidence.sha256:
        raise ValueError("Original evidence does not match the operator's SHA-256")
    pending = _pending_rows(binding.pending_refs)
    seam = await _prove_seam(conn, binding, evidence, current, new_cwd, pending)
    archive_cut = _old_cuts(evidence.path, seam.old_end, binding, budget)
    indexed = await _indexed_rows(conn, binding.binding_id)
    unavailable = _unavailable_rows(evidence.path, indexed, seam.old_end)
    moved = [_move_pending(seam, row) for row in pending]
    start = min([seam.new_end, *(pending.start for pending in moved)])
    if start < binding.epoch_start:
        raise ValueError("A pending row would fall below the existing epoch floor")
    target_cuts = pin_cuts(current, {start, seam.new_end}, budget)
    if probe(evidence.path) != stamp:
        raise ValueError("Original evidence changed while proving the seam")
    archived = historical_record_path(home, binding.binding_id, evidence.sha256, compressed=False)
    return SplitProof(
        str(evidence.path),
        stamp,
        evidence.sha256,
        str(archived),
        binding.epoch_start if binding.clone_floor_ref is not None else None,
        seam,
        archive_cut,
        target_cuts[start],
        target_cuts[seam.new_end],
        tuple(item.ref() for item in moved),
        len(indexed),
        indexed[-1].seq if indexed else None,
        unavailable,
    )


def install_archive(proof: SplitProof, session_id: str) -> None:
    path = Path(proof.archived)
    directory = path.parent
    directory.parent.mkdir(parents=True, exist_ok=True)
    if not directory.exists():
        with TemporaryDirectory(dir=directory.parent, prefix=".rebind-") as tmp:
            staged = Path(tmp) / path.name
            _ = shutil.copyfile(proof.evidence, staged)
            if _sha256(staged) != proof.sha256:
                raise ValueError("Archived evidence failed the verified SHA-256")
            staged.chmod(0o400)
            if proof.archived_floor is not None:
                floor = staged.with_suffix(".floor")
                write_fork_floor(floor, session_id=session_id, floor=proof.archived_floor)
                floor.chmod(0o400)
            with staged.open("rb") as stream:
                fsync(stream.fileno())
            fsync_parent(staged)
            try:
                _ = staged.parent.rename(directory)
            except OSError:
                if not directory.exists():
                    raise
    floor_path = path.with_suffix(".floor")
    if proof.archived_floor is not None and (
        read_fork_floor(floor_path, session_id=session_id) != proof.archived_floor
        or floor_path.stat().st_mode & 0o222
    ):
        raise ValueError("The fixed archive path has a different or writable fork floor")
    if _sha256(path) != proof.sha256 or path.stat().st_mode & 0o222:
        raise ValueError("The fixed archive path already contains different or writable content")
    for ancestor in path.parents:
        if ancestor.name == "harness":
            break
        fsync_parent(ancestor)


async def publish_split(
    conn: AsyncConnection,
    *,
    agent: int,
    binding: SealedBinding,
    proof: SplitProof,
    target: str,
    transcript: str,
    placement_revision: int,
    process_generation: int,
    settled_keys: list[str],
    new_binding: UUID,
    archive_seal: UUID,
) -> None:
    from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
        insert_sources,
        publish_binding,
    )
    from services.agent_runner.agent_host.scheduling.record_recovery.model import (
        RECORD,
        BindingSpec,
        SourceRegistration,
    )

    await require_no_pending_usage(conn, binding.binding_id)
    indexed = await _indexed_rows(conn, binding.binding_id)
    if len(indexed) != proof.indexed_rows_checked or (
        indexed and indexed[-1].seq != proof.last_indexed_seq
    ):
        raise ValueError("The binding's index changed during the split")
    archive = Path(proof.archived)
    floor_ref = str(archive.with_suffix(".floor")) if proof.archived_floor is not None else None
    _ = await conn.execute(
        "UPDATE runtime_record_bindings SET state='sealed', machine=%s, clone_floor_ref=%s, "
        "revision=revision+1, interest=false WHERE binding_id=%s",
        (target, floor_ref, binding.binding_id),
    )
    if proof.unavailable:
        sealed = {item.seq: item for item in indexed}
        if any(sealed.get(row.seq) != row for row in proof.unavailable):
            raise ValueError("A reviewed unavailable index row changed")
        _ = await conn.execute(
            "UPDATE agent_runtime_events SET record_body_unavailable=true "
            "WHERE binding_id=%s AND seq=ANY(%s)",
            (binding.binding_id, [item.seq for item in proof.unavailable]),
        )
    cut = proof.archive_cut
    _ = await conn.execute(
        "INSERT INTO runtime_source_seals(binding_id,source_kind,seal_id,batch_digest) "
        "VALUES (%s,'record',%s,%s)",
        (binding.binding_id, archive_seal, proof.sha256),
    )
    _ = await conn.execute(
        "UPDATE runtime_source_watermarks SET locator=%s, source_identity=%s, range_end=%s, end_anchor_digest=%s, "
        "complete_position=%s, ordinal=%s, anchor_digest=%s, seal_id=%s "
        "WHERE binding_id=%s AND source_kind='record'",
        (
            str(archive),
            f"archive:{proof.sha256}",
            cut.position,
            cut.anchor_digest,
            cut.position,
            cut.ordinal,
            cut.anchor_digest,
            archive_seal,
            binding.binding_id,
        ),
    )
    spec = BindingSpec(
        new_binding,
        agent,
        binding.epoch,
        binding.session_id,
        "claude_code",
        target,
        placement_revision,
        process_generation,
        None,
    )
    if not await publish_binding(conn, spec, "active"):
        raise ValueError("The new record binding could not be published")
    await insert_sources(
        conn,
        new_binding,
        (
            SourceRegistration(
                RECORD,
                f"claude_code:{binding.session_id}",
                Path(transcript),
                binding.session_id,
                proof.target_start,
                proof.target_cut,
                proof.target_cut,
                settled_keys=tuple(settled_keys),
                pending_refs=proof.pending_refs,
            ),
        ),
    )
    statement, params = copy_record_publication_facts(
        binding.binding_id,
        new_binding,
        old_end=proof.archive_cut.position,
        new_floor=proof.target_start.position,
        new_end=proof.target_cut.position,
        new_anchor=proof.target_cut.anchor_digest,
    )
    if await (await conn.execute(statement, params)).fetchone() != (True,):
        raise ValueError("The old publication gate is beyond the archive cut")
    if proof.target_start != proof.target_cut:
        _ = await conn.execute(
            "UPDATE runtime_source_watermarks SET legacy_settled_cut=%s "
            "WHERE binding_id=%s AND source_kind='record'",
            (proof.target_start.position, new_binding),
        )
