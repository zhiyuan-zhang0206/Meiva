import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from psycopg.rows import class_row

from base.agents.history.transcript_timeline.record.fork_floor import fork_floor_path
from base.agents.history.transcript_timeline.record.harness import record_file
from base.api_contracts.agent_contract import Harness
from base.db.protocols import AsyncConnectionLike
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import RecordFile
from base.native_process.runtime_incarnation import RuntimeWriteLease
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    insert_sources,
    publish_binding,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceCut,
    SourceUnprovenError,
    pin_cut,
    pin_cuts,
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
class _Epoch:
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


def _existing_anchors(path: Path, end: int, existing: _Existing) -> list[tuple[int, str]]:
    if existing.locator != str(path):
        raise SourceUnprovenError("existing binding has a different source")
    anchors: list[tuple[int, str]] = []
    for position, digest in (
        (existing.epoch_start, existing.start_anchor_digest),
        (existing.complete_position, existing.anchor_digest),
        (existing.handoff_end, existing.handoff_anchor_digest),
    ):
        if position is None or digest is None or position > end:
            raise SourceUnprovenError("existing source watermark cannot be verified")
        anchors.append((position, digest))
    return anchors


def _prepare_sources(
    record: SessionRecord,
    local: LocalSessionSources,
    epoch: _Epoch,
    existing: _Existing | None,
    budget: ReadBudget,
) -> tuple[SourceRegistration, ...]:
    path = local.record
    transcript = record_file(record.harness, path)
    end = transcript.complete_record_end()
    if end != transcript.size():
        raise SourceUnprovenError("provider record has an incomplete final row")
    anchors = (
        _existing_anchors(path, end, existing)
        if existing is not None and existing.state == "active"
        else []
    )
    start = anchors[0][0] if anchors else max(local.fork_floor or 0, epoch.source_start or 0)
    if end < start:
        raise SourceUnprovenError("external record ends before its epoch start")
    cuts = pin_cuts(path, {start, end, *(position for position, _ in anchors)}, budget)
    if any(cuts[position].anchor_digest != digest for position, digest in anchors):
        raise SourceUnprovenError("the verified record prefix disagrees with its watermark")
    ledger_end = ZERO_CUT
    if local.input_ledger is not None and local.input_ledger.is_file():
        ledger_end = pin_cut(
            local.input_ledger, RecordFile(local.input_ledger).complete_end(), budget
        )
    return settled_record_sources(
        record.harness, record.session_id, local, cuts[start], cuts[end], ledger_end
    )


async def _read_epoch(conn: AsyncConnectionLike, agent_id: int, epoch_id: int) -> _Epoch:
    async with conn.cursor(row_factory=class_row(_Epoch)) as cur:
        _ = await cur.execute(
            """
            SELECT e.source_start, m.fork_source_agent_id IS NOT NULL AS forked,
                   COALESCE((to_jsonb(m)->>'transfer_revision')::int, 0) AS placement_revision
            FROM agent_harness_epochs e JOIN agents_meta m ON m.id=e.agent_id
            WHERE e.agent_id=%s AND e.seq=%s
            """,
            (agent_id, epoch_id),
        )
        epoch = await cur.fetchone()
    if epoch is None:
        raise ValueError("record admission epoch disappeared")
    return epoch


async def _read_binding(
    conn: AsyncConnectionLike, agent_id: int, epoch_id: int
) -> _Existing | None:
    async with conn.cursor(row_factory=class_row(_Existing)) as cur:
        _ = await cur.execute(
            """
            SELECT b.binding_id, b.session_id, b.harness, b.machine, b.placement_revision,
                   b.process_generation, b.clone_floor_ref, b.state, w.locator, w.epoch_start,
                   w.start_anchor_digest, w.complete_position, w.anchor_digest,
                   w.handoff_end, w.handoff_anchor_digest
            FROM runtime_record_bindings b LEFT JOIN runtime_source_watermarks w
              ON w.binding_id=b.binding_id AND w.source_kind='record'
            WHERE b.agent_id=%s AND b.epoch=%s AND b.state IN ('active','launch_pending')
            FOR UPDATE OF b
            """,
            (agent_id, epoch_id),
        )
        return await cur.fetchone()


async def _reserve_first_session(
    conn: AsyncConnectionLike,
    agent_id: int,
    epoch_id: int,
    lease: RuntimeWriteLease,
    epoch: _Epoch,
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
    epoch: _Epoch,
    existing: _Existing | None,
    record: SessionRecord,
    local: LocalSessionSources,
    sources: tuple[SourceRegistration, ...],
    new_id: Callable[[], UUID],
) -> None:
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
        return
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


async def bind_admitted_record(
    conn: AsyncConnectionLike,
    agent_id: int,
    lease: RuntimeWriteLease,
    *,
    registry: FileSessionRegistry,
    home: Path,
    environ: Mapping[str, str],
    budget: ReadBudget,
    new_id: Callable[[], UUID],
) -> None:
    if lease.epoch is None:
        raise ValueError("record admission requires a harness epoch")
    epoch_id = lease.epoch
    epoch = await _read_epoch(conn, agent_id, epoch_id)
    existing = await _read_binding(conn, agent_id, epoch_id)
    record = await asyncio.to_thread(registry.load, agent_id, harness=lease.harness)
    expected_session = _expected_session(lease, existing)
    if record is None:
        await _reserve_first_session(
            conn, agent_id, epoch_id, lease, epoch, existing, expected_session, home, new_id
        )
        return
    if (
        record.agent_id != agent_id
        or record.harness != lease.harness
        or expected_session not in (None, record.session_id)
    ):
        raise SourceUnprovenError("the registry session disagrees with the admitted writer")
    local = await asyncio.to_thread(locate_session, record, environ=environ, meiva_home=home)
    if local is None or not local.record.is_file():
        raise SourceUnprovenError("the expected provider record file is unavailable")
    sources = await asyncio.to_thread(_prepare_sources, record, local, epoch, existing, budget)
    await _write_admitted_binding(
        conn, agent_id, epoch_id, lease, epoch, existing, record, local, sources, new_id
    )


def _expected_session(lease: RuntimeWriteLease, existing: _Existing | None) -> str | None:
    if existing is None:
        return lease.session_id
    if existing.harness != lease.harness or existing.machine != lease.machine:
        raise ValueError("existing binding is assigned to a different writer")
    if lease.session_id is not None and existing.session_id not in (None, lease.session_id):
        raise ValueError("existing binding does not match the current epoch session")
    return lease.session_id or existing.session_id
