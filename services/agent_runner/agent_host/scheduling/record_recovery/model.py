# meiva:link services/agent_runner/agent_host/lifecycle/docs/record-recovery.md

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from base.agents.runtime_events.pending_publication import PendingPublication
from base.agents.runtime_events.timing import BlockIdentity
from base.lm.harness.antigravity.transcript.input_store import InputBindingLocation, InputBindingRef
from base.lm.harness.session.transcript.record_file import FileRow
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    FileBatch,
    SourceCandidate,
    SourceCut,
)

RECORD = "record"
TIMING = "timing"
LEDGER = "input_ledger"
_SOURCE_KINDS = frozenset((RECORD, TIMING, LEDGER))


@dataclass(frozen=True, slots=True)
class BindingSpec:
    binding_id: UUID
    agent_id: int
    epoch: int
    session_id: str | None
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    clone_floor_ref: str | None = None


@dataclass(frozen=True, slots=True)
class SourceRegistration:
    kind: str
    identity: str
    path: Path
    revision: str
    start: SourceCut
    settled: SourceCut
    handoff: SourceCut
    range_end: int | None = None
    settled_keys: tuple[str, ...] = ()
    pending_refs: tuple[str, ...] = ()
    prior_end: SourceCut | None = None

    def __post_init__(self) -> None:
        if self.kind not in _SOURCE_KINDS or not self.identity or not self.revision:
            raise ValueError("invalid record source")
        if not self.path.is_absolute():
            raise ValueError("a record source locator must be absolute on its owning machine")
        if not 0 <= self.start.position <= self.settled.position <= self.handoff.position:
            raise ValueError("unordered record handoff cuts")
        if self.range_end is not None and self.handoff.position != self.range_end:
            raise ValueError("the end of an imported closed range must be its handoff cut")


@dataclass(frozen=True, slots=True)
class SourceWatermark:
    binding_id: UUID
    source_kind: str
    source_identity: str
    locator: str
    record_revision: str
    epoch_start: int
    legacy_settled_cut: int
    handoff_end: int
    range_end: int | None
    complete_position: int
    ordinal: int
    anchor_digest: str
    pending_refs: list[str]
    settled_keys: list[str]
    seal_id: UUID | None
    observation: str | None
    start_anchor_digest: str
    handoff_anchor_digest: str
    end_anchor_digest: str | None

    @property
    def cut(self) -> SourceCut:
        return SourceCut(self.complete_position, self.ordinal, self.anchor_digest)


@dataclass(frozen=True, slots=True)
class RecoveryBinding:
    binding_id: UUID
    agent_id: int
    epoch: int
    session_id: str
    harness: str
    machine: str
    placement_revision: int
    process_generation: int
    revision: int
    state: str


@dataclass(frozen=True, slots=True)
class PreparedSource:
    binding: RecoveryBinding
    watermark: SourceWatermark
    batch: FileBatch
    observation: str | None
    ledger_entries: tuple[SourceCandidate, ...] = ()
    timeline_input_keys: tuple[tuple[int, str], ...] = ()
    timeline_reasoning_ms: tuple[tuple[int, int], ...] = ()
    timeline_prefix: tuple[FileRow, ...] = ()
    timeline_pending: tuple[tuple[TimelinePending, SourceCandidate], ...] = ()
    timeline_waiting: tuple[TimelinePending, ...] = ()
    timeline_relocated_inputs: tuple[FileRow, ...] = ()
    input_locations: tuple[InputBindingLocation, ...] = ()

    @property
    def unproven_inputs(self) -> tuple[InputBindingRef, ...]:
        return tuple(item.ref for item in self.input_locations if item.current_offset is None)


_TIMELINE_PENDING_PREFIX = "timeline-row:"


@dataclass(frozen=True, slots=True)
class PendingRevision:
    start: int
    end: int
    digest: str


@dataclass(frozen=True, slots=True)
class TimelinePending:
    start: int
    end: int
    digest: str
    turn_id: UUID
    identity: str | None = None
    following: PendingRevision | None = None

    def ref(self) -> str:
        locator = f"{_TIMELINE_PENDING_PREFIX}{self.start}:{self.end}:{self.digest}:{self.turn_id}"
        if self.identity is not None:
            locator = f"{locator}:{self.identity}"
        if self.following is None:
            return locator
        return f"{locator}|{self.following.start}:{self.following.end}:{self.following.digest}"

    @staticmethod
    def is_ref(ref: str) -> bool:
        return ref.startswith(_TIMELINE_PENDING_PREFIX)

    @classmethod
    def parse(cls, ref: str) -> TimelinePending:
        locator, sep, next_locator = ref.partition("|")
        start, end, digest, turn, *identity = locator.removeprefix(_TIMELINE_PENDING_PREFIX).split(
            ":", 4
        )
        following = None
        if sep:
            next_start, next_end, next_digest = next_locator.split(":")
            following = PendingRevision(int(next_start), int(next_end), next_digest)
        return cls(int(start), int(end), digest, UUID(turn), next(iter(identity), None), following)


@dataclass(frozen=True, slots=True)
class TimelineSeal:
    head: int | None = None
    matched: tuple[BlockIdentity, ...] = ()
    pending: tuple[str, ...] | None = None
    file_derived: tuple[tuple[str, int], ...] = ()
    untimed_rows: int = 0
    unresolved_publications: tuple[PendingPublication, ...] = ()
    sealed: tuple[BlockIdentity, ...] = ()
