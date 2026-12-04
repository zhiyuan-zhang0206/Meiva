# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

import threading
from dataclasses import dataclass, replace
from uuid import UUID

from base.clock import Timers
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session.transcript.record_file import RecordReadBudgetError
from base.log import logger
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import PriorRange
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ZERO_CUT,
    ReadBudget,
    SourceUnprovenError,
    pin_complete_end,
    pin_cuts,
)
from services.agent_runner.agent_host.scheduling.record_recovery.locators import LocalSessionSources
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
    placement_revision: int
    has_binding: bool


@dataclass(frozen=True, slots=True)
class EndedBindingRow:
    binding_id: UUID
    agent_id: int
    epoch: int
    session_id: str | None
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    clone_floor_ref: str | None
    state: str
    source_end: int | None
    locator: str | None
    complete_position: int | None
    handoff_end: int | None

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


@dataclass(frozen=True, slots=True)
class EndedWakeRow:
    agent_id: int
    epoch: int


@dataclass(frozen=True, slots=True)
class SkippedEndedEpochRow:
    seq: int
    harness: str
    source_start: int
    source_end: int


class RetryBackoff:
    def __init__(self, timers: Timers | None = None) -> None:
        self._timers = timers
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, int, int], tuple[float, float]] = {}

    def set_timers(self, timers: Timers) -> None:
        with self._lock:
            self._timers = timers

    def is_backed_off(self, kind: str, agent_id: int, epoch: int) -> bool:
        with self._lock:
            if self._timers is None:
                return False
            entry = self._entries.get((kind, agent_id, epoch))
            if entry is None:
                return False
            return self._timers.monotonic() < entry[0]

    def record(self, kind: str, agent_id: int, epoch: int) -> None:
        with self._lock:
            if self._timers is None:
                return
            key = (kind, agent_id, epoch)
            now = self._timers.monotonic()
            prev = self._entries.get(key)
            delay = _BACKOFF_INITIAL_S if prev is None else min(prev[1] * 2.0, _BACKOFF_MAX_S)
            if key not in self._entries and len(self._entries) >= _MAX_BACKOFF_KEYS:
                del self._entries[next(iter(self._entries))]
            self._entries[key] = (now + delay, delay)

    def clear(self, kind: str, agent_id: int, epoch: int) -> None:
        with self._lock:
            _ = self._entries.pop((kind, agent_id, epoch), None)


def matches_launch(record: SessionRecord, spec: BindingSpec) -> bool:
    if record.agent_id != spec.agent_id or record.harness != spec.harness:
        return False
    if spec.session_id is None:
        return record.generation == spec.process_generation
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
    existing_session: bool,
) -> tuple[BindingSpec, tuple[SourceRegistration, ...]] | None:
    try:
        return build_launch_sources(
            spec,
            record,
            local,
            budget,
            source_start=source_start,
            prior=prior,
            existing_session=existing_session,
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


def _resolve_start_offset(
    spec: BindingSpec,
    record: SessionRecord,
    local: LocalSessionSources,
    budget: ReadBudget,
    *,
    source_start: int | None,
    prior: PriorRange | None,
    existing_session: bool,
) -> tuple[int, int | None] | None:
    floor = local.fork_floor or 0
    if prior is not None:
        if prior.range_end is None:
            logger.warning(
                "record binding registration blocked for agent {} epoch {} harness {} "
                "session {}: prior binding on same file has no range_end",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                record.session_id,
            )
            return None
        if source_start is not None and prior.range_end > max(floor, source_start):
            logger.warning(
                "record binding registration blocked for agent {} epoch {} harness {} "
                "session {}: source_start={} precedes prior range_end={}",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                record.session_id,
                source_start,
                prior.range_end,
            )
            return None
        start_offset = max(floor, prior.range_end)
        if source_start is not None and start_offset < source_start:
            logger.warning(
                "record binding for agent {} epoch {} harness {} session {} absorbs "
                "gap [{}, {}) from prior range_end to epoch source_start",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                record.session_id,
                start_offset,
                source_start,
            )
        prior_end_offset = prior.range_end if prior.range_end < start_offset else None
        return start_offset, prior_end_offset
    if source_start is None and existing_session:
        eof_cut = pin_complete_end(local.record, budget)
        if eof_cut.position > floor:
            logger.warning(
                "record binding for agent {} epoch {} harness {} session {} has unknown "
                "source_start; starting at current EOF={} so earlier bytes [{}, {}) are not imported",
                spec.agent_id,
                spec.epoch,
                spec.harness,
                record.session_id,
                eof_cut.position,
                floor,
                eof_cut.position,
            )
            return eof_cut.position, None
        return floor, None
    return max(floor, source_start or 0), None


def build_launch_sources(
    spec: BindingSpec,
    record: SessionRecord,
    local: LocalSessionSources,
    budget: ReadBudget,
    *,
    source_start: int | None,
    prior: PriorRange | None,
    existing_session: bool,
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
        existing_session=existing_session,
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
