from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from unicodedata import normalize

from base.api_contracts.runtime_event import truncate_utc_ms
from base.log import logger

MAX_TIMELINE_OBSERVATIONS = 4096
TIMELINE_DRAIN_SECONDS = 2.5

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
    reply_digest: str | None = None


def reply_text_digest(text: str) -> str:
    normalized = normalize("NFC", text.replace("\r\n", "\n").replace("\r", "\n").strip())
    return sha256(normalized.encode("utf-8")).hexdigest()


@dataclass(slots=True)
class TimingCoverage:
    observed: int = 0
    matched: int = 0
    file_rows: int = 0
    unkeyed: int = 0
    evicted: int = 0
    agent_id: int | None = None
    harness: str | None = None
    now: Callable[[], datetime] | None = None
    started_at: datetime | None = None
    closed: bool = False
    reported: bool = False

    @property
    def file_derived(self) -> int:
        return max(self.file_rows, self.unkeyed)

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
        self._last_closed_at: dict[int, datetime] = {}

    def open_turn(
        self,
        turn_id: str,
        *,
        agent_id: int,
        harness: str,
        now: Callable[[], datetime] | None = None,
        started_at: datetime | None = None,
    ) -> None:
        coverage = self._coverage(turn_id)
        coverage.agent_id = agent_id
        coverage.harness = harness
        coverage.now = now
        if started_at is not None:
            coverage.started_at = started_at

    def active_turn(self, agent_id: int) -> tuple[str, datetime | None] | None:
        active = [
            (turn_id, coverage.started_at)
            for turn_id, coverage in self._turns.items()
            if coverage.agent_id == agent_id and not coverage.closed
        ]
        return active[0] if len(active) == 1 else None

    def end_turn(self, turn_id: str, *, ended_at: datetime | None = None) -> None:
        if (coverage := self._turns.get(turn_id)) is not None:
            closed_at = (
                truncate_utc_ms(ended_at)
                if ended_at is not None
                else (truncate_utc_ms(coverage.now()) if coverage.now is not None else None)
            )
            if coverage.agent_id is not None and closed_at is not None:
                prior = self._last_closed_at.get(coverage.agent_id)
                if prior is None or closed_at > prior:
                    self._last_closed_at[coverage.agent_id] = closed_at
            coverage.closed = True
            coverage.now = None
            self._report_if_settled(turn_id, coverage)

    def last_closed_at(self, agent_id: int) -> datetime | None:
        return self._last_closed_at.get(agent_id)

    def turn_closed(self, turn_id: str) -> bool:
        coverage = self._turns.get(turn_id)
        return coverage is not None and coverage.closed

    def active_upper_bound(self, turn_id: str) -> datetime | None:
        coverage = self._turns.get(turn_id)
        return truncate_utc_ms(coverage.now()) if coverage is not None and coverage.now else None

    def note_unkeyed(self, turn_id: str) -> None:
        self._coverage(turn_id).unkeyed += 1

    def _coverage(self, turn_id: str) -> TimingCoverage:
        coverage = self._turns.setdefault(turn_id, TimingCoverage())
        if len(self._turns) > self._capacity:
            old_turn, old_coverage = self._turns.popitem(last=False)
            if old_coverage.unmatched and not old_coverage.reported:
                logger.warning("Evicted unsettled runtime timing coverage for turn {}", old_turn)
        return coverage

    def take_coverage(self, turn_id: str) -> TimingCoverage:
        return self._turns.pop(turn_id, TimingCoverage())

    def note_file_timings(self, counts: Mapping[str, int]) -> None:
        for turn_id, count in counts.items():
            if (coverage := self._turns.get(turn_id)) is not None and not coverage.reported:
                coverage.file_rows += count

    def observe(
        self, identity: BlockIdentity, observation: BlockObservation, *, initial: bool
    ) -> BlockIdentity | None:
        if identity not in self._blocks:
            if not initial:
                return None
            self._coverage(identity.turn_id).observed += 1
        self._blocks[identity] = observation
        if len(self._blocks) > self._capacity:
            oldest, _ = self._blocks.popitem(last=False)
            if (coverage := self._turns.get(oldest.turn_id)) is not None:
                coverage.evicted += 1
                self._report_if_settled(oldest.turn_id, coverage)
            return oldest
        return None

    def get(self, identity: BlockIdentity) -> BlockObservation | None:
        return self._blocks.get(identity)

    def has_turn_or_reply_observation(
        self, agent_id: int, turn_id: str | None, block_id: str
    ) -> bool:
        if turn_id is None:
            return any(turn.agent_id == agent_id for turn in self._turns.values())
        if self._observed_turn(agent_id, turn_id):
            return True
        return any(
            identity.kind == "reply"
            and identity.block_id == block_id
            and self._observed_turn(agent_id, identity.turn_id)
            for identity in self._blocks
        )

    def _observed_turn(self, agent_id: int, turn_id: str) -> bool:
        coverage = self._turns.get(turn_id)
        return coverage is not None and coverage.agent_id == agent_id

    def match_record_block(
        self, agent_id: int, kind: str, block_id: str
    ) -> tuple[BlockIdentity, BlockObservation] | None:
        matches = [
            (identity, reading)
            for identity, reading in self._blocks.items()
            if identity.kind == kind
            and identity.block_id == block_id
            and self._observed_turn(agent_id, identity.turn_id)
        ]
        return matches[0] if len(matches) == 1 else None

    def match_reply(
        self, agent_id: int, block_id: str, turn_id: str | None, digest: str | None = None
    ) -> tuple[BlockIdentity, BlockObservation] | None:
        if turn_id is not None:
            identity = BlockIdentity(turn_id, "reply", block_id)
            if (reading := self.get(identity)) is not None and self._is_reply_match(
                agent_id, identity, reading, digest
            ):
                return identity, reading
        matches = [
            (identity, reading)
            for identity, reading in self._blocks.items()
            if identity.kind == "reply"
            and identity.block_id == block_id
            and self._is_reply_match(agent_id, identity, reading, digest)
        ]
        return matches[0] if len(matches) == 1 else None

    def _is_reply_match(
        self, agent_id: int, identity: BlockIdentity, reading: BlockObservation, digest: str | None
    ) -> bool:
        return (
            self._observed_turn(agent_id, identity.turn_id)
            and reading.reply_digest is not None
            and (digest is None or reading.reply_digest == digest)
        )

    def acknowledge(self, identities: Iterable[BlockIdentity]) -> None:
        for identity in identities:
            if self._blocks.pop(identity, None) is not None:
                coverage = self._turns.get(identity.turn_id)
                if coverage is not None:
                    coverage.matched += 1
                    self._report_if_settled(identity.turn_id, coverage)

    def _report_if_settled(self, turn_id: str, coverage: TimingCoverage) -> None:
        if (
            not coverage.closed
            or coverage.reported
            or coverage.agent_id is None
            or coverage.unmatched != coverage.evicted
        ):
            return
        coverage.reported = True
        log = logger.warning if coverage.unmatched else logger.info
        log(
            "Runtime timeline timing coverage for agent {} on {}",
            coverage.agent_id,
            coverage.harness,
            event="runtime_timeline_timing_coverage",
            agent_id=coverage.agent_id,
            harness=coverage.harness,
            turn_id=turn_id,
            observed=coverage.observed,
            matched=coverage.matched,
            file_derived=coverage.file_derived,
            unmatched=coverage.unmatched,
        )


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

    def call_end(self, call_key: str | None) -> datetime | None:
        return self._call_ended.get(call_key) if call_key is not None else None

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
