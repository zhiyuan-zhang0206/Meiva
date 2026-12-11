# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import asyncio
import threading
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
from base.clock import Timers
from base.db.protocols import AsyncConnectionLike, AsyncPool
from base.deploy.schema.forward_markers import RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeWriteLease
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    PriorRange,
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
    pin_complete_end,
    pin_cuts,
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

_BACKOFF_INITIAL_S = 5.0
_BACKOFF_MAX_S = 300.0
_MAX_BACKOFF_KEYS = 2048


@dataclass(frozen=True, slots=True)
class OpenEpochRow:
    seq: int
    harness: str
    session_id: str | None
    source_start: int | None
    forked: bool
    has_binding: bool
    stream_active: bool


@dataclass(frozen=True, slots=True)
class LaunchBindingRow:
    binding_id: UUID
    agent_id: int
    epoch: int
    session_id: str | None
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    clone_floor_ref: str | None
    source_start: int | None
    switched: bool = False

    def spec(self) -> BindingSpec:
        return BindingSpec(
            self.binding_id,
            self.agent_id,
            self.epoch,
            self.session_id,
            self.harness,
            self.machine,
            self.placement_revision,
            self.process_generation,
            self.clone_floor_ref,
        )


@dataclass(frozen=True, slots=True)
class UnboundEpochRow:
    agent_id: int
    seq: int
    harness: str
    session_id: str | None


class UnboundBackoff:
    def __init__(self, timers: Timers | None = None) -> None:
        self._timers = timers
        self._lock = threading.Lock()
        self._entries: dict[tuple[int, int], tuple[float, float]] = {}

    def set_timers(self, timers: Timers) -> None:
        with self._lock:
            self._timers = timers

    def is_backed_off(self, agent_id: int, epoch: int) -> bool:
        with self._lock:
            if self._timers is None:
                return False
            entry = self._entries.get((agent_id, epoch))
            return entry is not None and self._timers.monotonic() < entry[0]

    def record(self, agent_id: int, epoch: int) -> None:
        with self._lock:
            if self._timers is None:
                return
            key = (agent_id, epoch)
            now = self._timers.monotonic()
            prev = self._entries.get(key)
            delay = _BACKOFF_INITIAL_S if prev is None else min(prev[1] * 2.0, _BACKOFF_MAX_S)
            if key not in self._entries and len(self._entries) >= _MAX_BACKOFF_KEYS:
                del self._entries[next(iter(self._entries))]
            self._entries[key] = (now + delay, delay)

    def clear(self, agent_id: int, epoch: int) -> None:
        with self._lock:
            _ = self._entries.pop((agent_id, epoch), None)

    def active_pairs(self) -> tuple[list[int], list[int]]:
        with self._lock:
            if self._timers is None or not self._entries:
                return [], []
            now = self._timers.monotonic()
            agents: list[int] = []
            epochs: list[int] = []
            for (agent_id, epoch), (retry_at, _delay) in self._entries.items():
                if now < retry_at:
                    agents.append(agent_id)
                    epochs.append(epoch)
            return agents, epochs


def matches_launch(record: SessionRecord, spec: BindingSpec, *, switched: bool = False) -> bool:
    if record.agent_id != spec.agent_id or record.harness != spec.harness:
        return False
    if spec.session_id is None:
        return (
            record.generation >= spec.process_generation
            if switched
            else record.generation == spec.process_generation
        )
    return record.session_id == spec.session_id and record.generation >= spec.process_generation


def log_registry_failure(agent_id: int, exc: Exception) -> None:
    logger.warning("record launch registry deferred for agent {}: {}", agent_id, type(exc).__name__)


def build_launch_sources_safe(
    spec: BindingSpec,
    record: SessionRecord,
    local: LocalSessionSources,
    budget: ReadBudget,
    *,
    source_start: int | None,
    prior: PriorRange | None,
    session_new_in_epoch: bool,
) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
    try:
        return build_launch_sources(
            spec,
            record,
            local,
            budget,
            source_start=source_start,
            prior=prior,
            session_new_in_epoch=session_new_in_epoch,
        )
    except (OSError, TypeError, ValueError, SourceUnprovenError, RecordReadBudgetError) as exc:
        logger.warning(
            "record binding registration deferred for agent {} epoch {} harness {}: {}",
            spec.agent_id,
            spec.epoch,
            spec.harness,
            exc,
        )
        return None


def _prior_end_position(spec: BindingSpec, record: SessionRecord, prior: PriorRange) -> int | None:
    if prior.range_end is not None:
        return prior.range_end
    if prior.state == "active" and prior.epoch < spec.epoch and prior.epoch_ended:
        return prior.effective_end
    logger.warning(
        "record binding registration blocked for agent {} epoch {} harness {} "
        "session {}: prior binding {} (epoch {}, state={}) has no range_end",
        spec.agent_id,
        spec.epoch,
        spec.harness,
        record.session_id,
        prior.binding_id,
        prior.epoch,
        prior.state,
    )
    return None


def _resolve_start_offset(
    spec: BindingSpec,
    record: SessionRecord,
    local: LocalSessionSources,
    budget: ReadBudget,
    *,
    source_start: int | None,
    prior: PriorRange | None,
    session_new_in_epoch: bool,
) -> tuple[int, int | None] | None:
    floor = local.fork_floor or 0
    if source_start is not None:
        start_offset = max(floor, source_start)
    elif session_new_in_epoch:
        start_offset = floor
    else:
        eof_cut = pin_complete_end(local.record, budget)
        start_offset = max(floor, eof_cut.position)
        if start_offset > floor:
            logger.warning(
                "record binding for agent {} epoch {} harness {} session {} has unknown "
                "source_start on existing session; starting at current EOF={} with "
                "unprocessed byte range [{}, {})",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                record.session_id,
                start_offset,
                floor,
                start_offset,
            )
    if prior is None:
        return start_offset, None
    prior_end = _prior_end_position(spec, record, prior)
    if prior_end is None:
        return None
    if start_offset < prior_end:
        logger.warning(
            "record binding registration blocked for agent {} epoch {} harness {} "
            "session {}: start_offset={} precedes prior committed position={}",
            spec.agent_id,
            spec.epoch,
            spec.harness,
            record.session_id,
            start_offset,
            prior_end,
        )
        return None
    if start_offset > prior_end:
        logger.warning(
            "record binding for agent {} epoch {} harness {} session {} leaves "
            "unprocessed byte range [{}, {}) before source_start after prior binding {} epoch {}",
            spec.agent_id,
            spec.epoch,
            spec.harness,
            record.session_id,
            prior_end,
            start_offset,
            prior.binding_id,
            prior.epoch,
        )
        return start_offset, prior_end
    return start_offset, None


def build_launch_sources(
    spec: BindingSpec,
    record: SessionRecord,
    local: LocalSessionSources,
    budget: ReadBudget,
    *,
    source_start: int | None,
    prior: PriorRange | None,
    session_new_in_epoch: bool,
) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
    if not local.record.is_file():
        return None
    resolved = _resolve_start_offset(
        spec,
        record,
        local,
        budget,
        source_start=source_start,
        prior=prior,
        session_new_in_epoch=session_new_in_epoch,
    )
    if resolved is None:
        return None
    start_offset, prior_end_offset = resolved
    if start_offset == 0 and prior_end_offset is None:
        start = ZERO_CUT
        prior_end = None
    else:
        positions = {start_offset} if prior_end_offset is None else {start_offset, prior_end_offset}
        cuts = pin_cuts(local.record, positions, budget)
        start = cuts[start_offset]
        prior_end = None if prior_end_offset is None else cuts[prior_end_offset]
    attached = replace(spec, session_id=record.session_id)
    main = SourceRegistration(
        RECORD,
        f"{spec.harness}:{record.session_id}",
        local.record,
        record.session_id,
        start,
        start,
        start,
        prior_end=prior_end,
    )
    sidecars = tuple(
        SourceRegistration(
            kind,
            f"{main.identity}:{kind}",
            path,
            main.revision,
            ZERO_CUT,
            ZERO_CUT,
            ZERO_CUT,
        )
        for kind, path in ((TIMING, local.timing), (LEDGER, local.input_ledger))
        if path is not None
    )
    return attached, (main, *sidecars)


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
    home: Path,
    new_id: Callable[[], UUID],
) -> None:
    if existing is not None:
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
    check_stamps: Callable[[], None],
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
            home,
            new_id,
        )
    elif local is not None:
        binding_id = await _write_admitted_binding(
            conn, agent_id, lease.epoch, lease, expected, existing, record, local, sources, new_id
        )
        cut = sources[0].settled
        await require_record_input(conn, binding_id, cut.position, cut.anchor_digest)
    check_stamps()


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
                "SELECT name FROM schema_migrations WHERE name IN (%s, %s)",
                (RUNTIME_STREAM_ADMISSION, RUNTIME_TIMELINE_INDEX),
            )
            if len(await marker.fetchall()) != 2:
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
    else:
        _require_first_session(candidate, existing)
    bind = partial(
        _commit_prepared_record,
        candidate=candidate,
        existing=existing,
        record=record,
        local=local,
        sources=sources,
        home=home,
        new_id=new_id,
        check_stamps=partial(
            _verify_files, registry_path, registry_stamp, verified, matches=_matches_stamp
        ),
    )
    return PreparedRecordActivation(
        bind,
        partial(
            _verify_files, registry_path, registry_stamp, verified, matches=VerifiedFileEnd.matches
        ),
    )


def _require_first_session(candidate: _Candidate, existing: _Existing | None) -> None:
    if _expected_session(candidate, existing) is not None or candidate.source_start is not None:
        raise SourceUnprovenError("the expected provider session has no registry entry")
    if existing is not None and existing.state != "launch_pending":
        raise SourceUnprovenError("an existing record binding has no local registry entry")


def _validate_session(
    agent_id: int, candidate: _Candidate, existing: _Existing | None, record: SessionRecord
) -> None:
    if (
        record.agent_id != agent_id
        or record.harness != candidate.harness
        or _expected_session(candidate, existing) not in (None, record.session_id)
    ):
        raise SourceUnprovenError("the registry session disagrees with the admitted writer")


def _matches_stamp(record: VerifiedFileEnd) -> bool:
    return probe(record.path) == record.stamp


def _verify_files(
    registry_path: Path,
    registry_stamp: SourceStamp | None,
    verified: tuple[VerifiedFileEnd, ...],
    *,
    matches: Callable[[VerifiedFileEnd], bool],
) -> None:
    try:
        unchanged = probe(registry_path) == registry_stamp and all(
            matches(item) for item in verified
        )
    except (OSError, SourceUnprovenError) as exc:
        raise AdmittedRecordChangedError("the external record changed after sampling") from exc
    if not unchanged:
        raise AdmittedRecordChangedError("the external record changed after sampling")
