from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from base.api_contracts.runtime_event import truncate_utc_ms

MAX_TIMELINE_OBSERVATIONS = 4096

_INSTANT_KINDS = frozenset(
    {
        "input",
        "turn_opened",
        "turn_ended",
        "harness_switch",
        "compact",
        "attachment",
        "system_return",
        "prompt",
        "standing_note",
        "input_ack",
        "context_membership",
        "timing_amendment",
        "fault",
        "history_gap",
    }
)


@dataclass(frozen=True, slots=True)
class BlockIdentity:
    turn_id: str
    kind: str
    block_id: str


@dataclass(frozen=True, slots=True)
class BlockObservation:
    started_at: datetime
    ended_at: datetime | None


@dataclass(slots=True)
class TimingCoverage:
    observed: int = 0
    matched: int = 0
    file_derived: int = 0

    @property
    def unmatched(self) -> int:
        return self.observed - self.matched


class ObservationLedger:
    def __init__(self, capacity: int) -> None:
        if capacity <= 0:
            raise ValueError("Observation capacity must be positive")
        self._capacity = capacity
        self._blocks: OrderedDict[BlockIdentity, BlockObservation] = OrderedDict()
        self._turns: OrderedDict[str, TimingCoverage] = OrderedDict()
        self._active: dict[str, set[str]] = {}

    def open_turn(self, turn_id: str) -> None:
        self._active[turn_id] = set()

    def end_turn(self, turn_id: str) -> None:
        _ = self._active.pop(turn_id, None)

    def is_active(self, turn_id: str) -> bool:
        return turn_id in self._active

    def note_unkeyed(self, turn_id: str, kind: str) -> None:
        if (kinds := self._active.get(turn_id)) is not None:
            kinds.add(kind)

    def waits_for_observation(self, identity: BlockIdentity) -> bool:
        kinds = self._active.get(identity.turn_id)
        return kinds is not None and identity.kind not in kinds

    def _coverage(self, turn_id: str) -> TimingCoverage:
        coverage = self._turns.setdefault(turn_id, TimingCoverage())
        if len(self._turns) > self._capacity:
            _ = self._turns.popitem(last=False)
        return coverage

    def take_coverage(self, turn_id: str) -> TimingCoverage:
        return self._turns.pop(turn_id, TimingCoverage())

    def note_file_timings(self, counts: Mapping[str, int]) -> None:
        for turn_id, count in counts.items():
            self._coverage(turn_id).file_derived += count

    def observe(
        self, identity: BlockIdentity, observation: BlockObservation
    ) -> BlockIdentity | None:
        if identity not in self._blocks:
            self._coverage(identity.turn_id).observed += 1
        self._blocks[identity] = observation
        if len(self._blocks) > self._capacity:
            oldest, _ = self._blocks.popitem(last=False)
            self.note_unkeyed(oldest.turn_id, oldest.kind)
            return oldest
        return None

    def get(self, identity: BlockIdentity) -> BlockObservation | None:
        return self._blocks.get(identity)

    def acknowledge(self, identities: Iterable[BlockIdentity]) -> None:
        for identity in identities:
            if self._blocks.pop(identity, None) is not None:
                coverage = self._turns.get(identity.turn_id)
                if coverage is not None:
                    coverage.matched += 1


class TurnTiming:
    def __init__(
        self,
        turn_started_at: datetime,
        *,
        cursor: datetime | None = None,
        call_ended: Mapping[str, datetime] | None = None,
        last_call_ended: datetime | None = None,
    ) -> None:
        start = truncate_utc_ms(turn_started_at)
        self.turn_started_at: datetime = start
        self.cursor: datetime = start if cursor is None else max(start, truncate_utc_ms(cursor))
        self._call_ended: dict[str, datetime] = (
            {k: truncate_utc_ms(v) for k, v in call_ended.items()} if call_ended else {}
        )
        self._last_call_ended: datetime | None = (
            truncate_utc_ms(last_call_ended) if last_call_ended is not None else None
        )

    def start_for(self, kind: str, *, call_key: str | None = None) -> datetime:
        if kind == "tool_result":
            if call_key is not None and call_key in self._call_ended:
                return self._call_ended[call_key]
            if self._last_call_ended is not None:
                return self._last_call_ended
        return self.cursor

    def finish(
        self,
        kind: str,
        started_at: datetime,
        observed_end: datetime,
        *,
        call_key: str | None = None,
    ) -> datetime:
        start = truncate_utc_ms(started_at)
        end = max(start, self.cursor, truncate_utc_ms(observed_end))
        self.cursor = end
        if kind == "tool_call":
            self._last_call_ended = end
            if call_key is not None:
                self._call_ended[call_key] = end
        return end

    def instant(self, observed_at: datetime) -> tuple[datetime, datetime]:
        at = max(self.cursor, truncate_utc_ms(observed_at))
        self.cursor = at
        return at, at

    def complete(
        self,
        kind: str,
        observed_end: datetime,
        *,
        call_key: str | None = None,
    ) -> tuple[datetime, datetime]:
        if kind in _INSTANT_KINDS:
            return self.instant(observed_end)
        started_at = self.start_for(kind, call_key=call_key)
        ended_at = self.finish(kind, started_at, observed_end, call_key=call_key)
        return started_at, ended_at
