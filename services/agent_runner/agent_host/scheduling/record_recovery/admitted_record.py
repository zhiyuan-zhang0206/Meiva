import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from uuid import UUID

from psycopg.rows import class_row

from agent.ownership.hosted import AdmittedRecordChangedError, PreparedRecordActivation
from base.agents.history.transcript_timeline.record.fork_floor import fork_floor_path
from base.agents.runtime_events.record_publication import require_record_input
from base.api_contracts.agent_contract import Harness
from base.db.protocols import AsyncConnectionLike, AsyncPool
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.native_process.runtime_incarnation import RuntimeWriteLease
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    insert_sources,
    publish_binding,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    PrefixCheck,
    ReadBudget,
    SourceCut,
    SourceStamp,
    SourceUnprovenError,
    VerifiedFileEnd,
    pin_file_end,
    prefix_checkpoint,
    probe,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import (
    LocalSessionSources,
    locate_session,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    LEDGER,
    RECORD,
    TIMING,
    BindingSpec,
    SourceRegistration,
)


def settled_record_sources(
    harness: str,
    session: str,
    local: LocalSessionSources,
    start: SourceCut,
    end: SourceCut,
    ledger_end: SourceCut,
) -> tuple[SourceRegistration, ...]:
    identity = f"{harness}:{session}"
    main = SourceRegistration(RECORD, identity, local.record, session, start, end, end)
    sidecars = tuple(
        SourceRegistration(kind, f"{identity}:{kind}", path, session, ZERO_CUT, cut, cut)
        for kind, path, cut in (
            (TIMING, local.timing, ZERO_CUT),
            (LEDGER, local.input_ledger, ledger_end),
        )
        if path is not None
    )
    return main, *sidecars


@dataclass(frozen=True)
class _Candidate:
    harness: str
    machine: str
    epoch: int | None
    session_id: str | None
    source_start: int | None
    forked: bool
    placement_revision: int


@dataclass(frozen=True)
class _Existing:
    binding_id: UUID
    session_id: str | None
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    clone_floor_ref: str | None
    state: str
    locator: str | None
    epoch_start: int | None
    start_anchor_digest: str | None
    complete_position: int | None
    anchor_digest: str | None
    handoff_end: int | None
    handoff_anchor_digest: str | None
    observation: str | None


def _existing_anchors(path: Path, existing: _Existing) -> list[tuple[int, str]]:
    if existing.locator != str(path):
        raise SourceUnprovenError("existing binding has a different source")
    anchors: list[tuple[int, str]] = []
    for position, digest in (
        (existing.epoch_start, existing.start_anchor_digest),
        (existing.complete_position, existing.anchor_digest),
        (existing.handoff_end, existing.handoff_anchor_digest),
    ):
        if position is None or digest is None:
            raise SourceUnprovenError("existing source watermark cannot be verified")
        anchors.append((position, digest))
    return anchors


def _pin_for_admission(
    path: Path,
    positions: set[int],
    budget: ReadBudget,
    proofs: dict[Path, VerifiedFileEnd],
    checkpoint: PrefixCheck | None = None,
) -> VerifiedFileEnd:
    before = probe(path)
    try:
        proof, _ = pin_file_end(
            path, positions, budget, previous=proofs.get(path), checkpoint=checkpoint
        )
    except (OSError, SourceUnprovenError) as exc:
        if probe(path) != before:
            raise AdmittedRecordChangedError(
                f"provider source changed during preflight: {path.name}"
            ) from exc
        raise
    proofs[path] = proof
    return proof


def _prepare_sources(
    record: SessionRecord,
    local: LocalSessionSources,
    candidate: _Candidate,
    existing: _Existing | None,
    budget: ReadBudget,
    proofs: dict[Path, VerifiedFileEnd],
) -> tuple[tuple[SourceRegistration, ...], tuple[VerifiedFileEnd, ...]]:
    anchors = (
        _existing_anchors(local.record, existing)
        if existing is not None and existing.state == "active"
        else []
    )
    start = anchors[0][0] if anchors else max(local.fork_floor or 0, candidate.source_start or 0)
    checkpoint = prefix_checkpoint(existing.observation) if existing is not None else None
    main = _pin_for_admission(
        local.record, {start, *(pos for pos, _ in anchors)}, budget, proofs, checkpoint
    )
    cuts = dict(main.cuts)
    if any(cuts[position].anchor_digest != digest for position, digest in anchors):
        raise SourceUnprovenError("the verified record prefix disagrees with its watermark")
    ledger = (
        _pin_for_admission(local.input_ledger, set(), budget, proofs)
        if local.input_ledger is not None and local.input_ledger.is_file()
        else None
    )
    sources = settled_record_sources(
        record.harness,
        record.session_id,
        local,
        cuts[start],
        main.cut,
        ZERO_CUT if ledger is None else ledger.cut,
    )
    return sources, (main,) if ledger is None else (main, ledger)


async def _read_candidate(
    conn: AsyncConnectionLike, agent_id: int, machine: str
) -> _Candidate | None:
    async with conn.cursor(row_factory=class_row(_Candidate)) as cur:
        _ = await cur.execute(
            """
            SELECT m.harness, m.machine, e.seq AS epoch, e.session_id, e.source_start,
                   m.fork_source_agent_id IS NOT NULL AS forked,
                   COALESCE((to_jsonb(m)->>'transfer_revision')::int, 0) AS placement_revision
            FROM agents_meta m
            LEFT JOIN agent_harness_epochs e ON e.agent_id=m.id AND e.ended_at IS NULL
            WHERE m.id=%s AND m.machine=%s AND m.harness<>'meiva'
              AND NOT EXISTS (
                  SELECT 1 FROM agent_runtime_streams s WHERE s.agent_id=m.id AND s.active
              )
            """,
            (agent_id, machine),
        )
        return await cur.fetchone()


async def _read_binding(
    conn: AsyncConnectionLike, agent_id: int, epoch_id: int
) -> _Existing | None:
    async with conn.cursor(row_factory=class_row(_Existing)) as cur:
        _ = await cur.execute(
            """
            SELECT b.binding_id, b.session_id, b.harness, b.machine, b.placement_revision,
                   b.process_generation, b.clone_floor_ref, b.state, w.locator, w.epoch_start,
                   w.start_anchor_digest, w.complete_position, w.anchor_digest,
                   w.handoff_end, w.handoff_anchor_digest, w.observation
            FROM runtime_record_bindings b LEFT JOIN runtime_source_watermarks w
              ON w.binding_id=b.binding_id AND w.source_kind='record'
            WHERE b.agent_id=%s AND b.epoch=%s AND b.state IN ('active','launch_pending')
            """,
            (agent_id, epoch_id),
        )
        return await cur.fetchone()


async def _reserve_first_session(
    conn: AsyncConnectionLike,
    agent_id: int,
    epoch_id: int,
    lease: RuntimeWriteLease,
    epoch: _Candidate,
    existing: _Existing | None,
    expected_session: str | None,
    home: Path,
    new_id: Callable[[], UUID],
) -> None:
    if expected_session is not None or epoch.source_start is not None:
        raise SourceUnprovenError("the expected provider session has no registry entry")
    if existing is not None:
        if existing.state != "launch_pending":
            raise SourceUnprovenError("an existing record binding has no local registry entry")
        return
    ref = fork_floor_path(home, agent_id, Harness(lease.harness)) if epoch.forked else None
    spec = BindingSpec(
        new_id(),
        agent_id,
        epoch_id,
        None,
        lease.harness,
        lease.machine,
        epoch.placement_revision,
        1,
        None if ref is None else str(ref),
    )
    if not await publish_binding(conn, spec, "launch_pending"):
        raise ValueError("could not reserve a first provider session")
    return


async def _write_admitted_binding(
    conn: AsyncConnectionLike,
    agent_id: int,
    epoch_id: int,
    lease: RuntimeWriteLease,
    epoch: _Candidate,
    existing: _Existing | None,
    record: SessionRecord,
    local: LocalSessionSources,
    sources: tuple[SourceRegistration, ...],
    new_id: Callable[[], UUID],
) -> UUID:
    main = sources[0]
    if existing is not None and existing.state == "active":
        _ = await conn.execute(
            """
            UPDATE runtime_source_watermarks
            SET legacy_settled_cut=%s, handoff_end=%s, handoff_anchor_digest=%s
            WHERE binding_id=%s AND source_kind='record'
            """,
            (
                main.settled.position,
                main.handoff.position,
                main.handoff.anchor_digest,
                existing.binding_id,
            ),
        )
        return existing.binding_id
    spec = BindingSpec(
        existing.binding_id if existing is not None else new_id(),
        agent_id,
        epoch_id,
        record.session_id,
        lease.harness,
        lease.machine,
        existing.placement_revision if existing is not None else epoch.placement_revision,
        record.generation,
        existing.clone_floor_ref
        if existing is not None
        else (None if local.fork_floor_ref is None else str(local.fork_floor_ref)),
    )
    if not await publish_binding(conn, spec, "active"):
        raise ValueError("could not publish the admitted record binding")
    await insert_sources(conn, spec.binding_id, sources)
    return spec.binding_id


async def _commit_prepared_record(
    conn: AsyncConnectionLike,
    agent_id: int,
    lease: RuntimeWriteLease,
    *,
    candidate: _Candidate,
    existing: _Existing | None,
    record: SessionRecord | None,
    local: LocalSessionSources | None,
    sources: tuple[SourceRegistration, ...],
    home: Path,
    new_id: Callable[[], UUID],
) -> None:
    if lease.epoch is None:
        raise AdmittedRecordChangedError("admission no longer has an external epoch")
    expected = replace(candidate, epoch=lease.epoch) if candidate.epoch is None else candidate
    current = await _read_candidate(conn, agent_id, lease.machine)
    if current != expected or await _read_binding(conn, agent_id, lease.epoch) != existing:
        raise AdmittedRecordChangedError("the external epoch or binding changed after preflight")
    if record is None:
        await _reserve_first_session(
            conn,
            agent_id,
            lease.epoch,
            lease,
            expected,
            existing,
            _expected_session(candidate, existing),
            home,
            new_id,
        )
    elif local is not None:
        binding_id = await _write_admitted_binding(
            conn, agent_id, lease.epoch, lease, expected, existing, record, local, sources, new_id
        )
        cut = sources[0].settled
        await require_record_input(conn, binding_id, cut.position, cut.anchor_digest)


def _expected_session(candidate: _Candidate, existing: _Existing | None) -> str | None:
    if existing is None:
        return candidate.session_id
    if existing.harness != candidate.harness or existing.machine != candidate.machine:
        raise ValueError("existing binding is assigned to a different writer")
    if candidate.session_id is not None and existing.session_id not in (None, candidate.session_id):
        raise ValueError("existing binding does not match the current epoch session")
    return candidate.session_id or existing.session_id


def prepare_admitted_record(
    agent_id: int,
    machine: str,
    *,
    pool: AsyncPool,
    registry: FileSessionRegistry,
    home: Path,
    environ: Mapping[str, str],
    budget: ReadBudget,
    new_id: Callable[[], UUID],
) -> Callable[[], Awaitable[PreparedRecordActivation | None]]:
    proofs: dict[Path, VerifiedFileEnd] = {}

    async def sample() -> PreparedRecordActivation | None:
        async with pool.connection() as conn:
            marker = await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_STREAM_ADMISSION,)
            )
            if await marker.fetchone() is None:
                return None
            candidate = await _read_candidate(conn, agent_id, machine)
            if candidate is None:
                return None
            existing = (
                None
                if candidate.epoch is None
                else await _read_binding(conn, agent_id, candidate.epoch)
            )
        return await asyncio.to_thread(
            _sample_record_files,
            agent_id,
            candidate,
            existing,
            registry,
            home,
            environ,
            budget,
            new_id,
            proofs,
        )

    return sample


def _sample_record_files(
    agent_id: int,
    candidate: _Candidate,
    existing: _Existing | None,
    registry: FileSessionRegistry,
    home: Path,
    environ: Mapping[str, str],
    budget: ReadBudget,
    new_id: Callable[[], UUID],
    proofs: dict[Path, VerifiedFileEnd],
) -> PreparedRecordActivation:
    registry_path = registry.path(agent_id, candidate.harness)
    registry_stamp = probe(registry_path)
    record = registry.load(agent_id, harness=candidate.harness)
    local = None
    sources: tuple[SourceRegistration, ...] = ()
    verified: tuple[VerifiedFileEnd, ...] = ()
    if record is not None:
        _validate_session(agent_id, candidate, existing, record)
        local = locate_session(record, environ=environ, meiva_home=home)
        if local is None or local.record.suffix == ".zst" or not local.record.is_file():
            raise SourceUnprovenError("the expected provider record file is unavailable")
        sources, verified = _prepare_sources(record, local, candidate, existing, budget, proofs)
    bind = partial(
        _commit_prepared_record,
        candidate=candidate,
        existing=existing,
        record=record,
        local=local,
        sources=sources,
        home=home,
        new_id=new_id,
    )
    return PreparedRecordActivation(
        bind, partial(_verify_files, registry_path, registry_stamp, verified)
    )


def _validate_session(
    agent_id: int, candidate: _Candidate, existing: _Existing | None, record: SessionRecord
) -> None:
    if (
        record.agent_id != agent_id
        or record.harness != candidate.harness
        or _expected_session(candidate, existing) not in (None, record.session_id)
    ):
        raise SourceUnprovenError("the registry session disagrees with the admitted writer")


def _verify_files(
    registry_path: Path, registry_stamp: SourceStamp | None, verified: tuple[VerifiedFileEnd, ...]
) -> None:
    try:
        unchanged = probe(registry_path) == registry_stamp and all(
            item.matches() for item in verified
        )
    except (OSError, SourceUnprovenError) as exc:
        raise AdmittedRecordChangedError(
            "the external record changed before admission commit"
        ) from exc
    if not unchanged:
        raise AdmittedRecordChangedError("the external record changed before admission commit")
