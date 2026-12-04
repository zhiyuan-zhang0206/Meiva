# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from zoneinfo import ZoneInfo

__all__ = [
    "BASELINE_DAYS",
    "FIVE_HOURS",
    "GLANCE",
    "HEARTBEAT_SECONDS",
    "LOOKBACK",
    "REPORT_WINDOW",
    "STALE_AFTER",
    "SWITCH_GAP",
    "WEEK",
    "AttentionPolicy",
    "AttentionReason",
    "AttentionSummary",
    "FocusEvent",
    "PriorReminder",
    "QuietHours",
    "QuotaState",
    "Segment",
    "UserSend",
    "count_switches",
    "quota_state",
    "reasons_to_remind",
    "segments",
    "summarize",
]

FIVE_HOURS = timedelta(hours=5)
WEEK = timedelta(days=7)
REPORT_WINDOW = timedelta(hours=1)
BASELINE_DAYS = 7

HEARTBEAT_SECONDS = 300
STALE_AFTER = timedelta(seconds=HEARTBEAT_SECONDS + 60)

GLANCE = timedelta(seconds=30)

SWITCH_GAP = timedelta(minutes=10)

LOOKBACK = SWITCH_GAP + STALE_AFTER


@dataclass(frozen=True, slots=True)
class FocusEvent:
    at: datetime
    client_id: str
    agent_id: int | None


@dataclass(frozen=True, slots=True)
class UserSend:
    at: datetime
    agent_id: int


@dataclass(frozen=True, slots=True)
class Segment:
    client_id: str
    agent_id: int
    start: datetime
    end: datetime

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


@dataclass(frozen=True, slots=True)
class QuietHours:
    start_hour: int
    end_hour: int
    timezone: str | None

    def __post_init__(self) -> None:
        for hour in (self.start_hour, self.end_hour):
            if not 0 <= hour <= 23:
                raise ValueError(f"quiet hour must be within 0..23, got {hour}")
        if self.timezone is not None:
            _ = ZoneInfo(self.timezone)

    def label(self) -> str:
        return f"{self.start_hour:02d}:00-{self.end_hour:02d}:00"

    def intervals(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        if self.timezone is None or self.start_hour == self.end_hour or end <= start:
            return []
        zone = ZoneInfo(self.timezone)
        first = start.astimezone(zone).date() - timedelta(days=1)
        last = end.astimezone(zone).date()
        out: list[tuple[datetime, datetime]] = []
        day = first
        while day <= last:
            begin = datetime(day.year, day.month, day.day, self.start_hour, tzinfo=zone)
            span_days = 0 if self.end_hour > self.start_hour else 1
            stop_day = day + timedelta(days=span_days)
            stop = datetime(stop_day.year, stop_day.month, stop_day.day, self.end_hour, tzinfo=zone)
            if begin < end and stop > start:
                out.append((begin.astimezone(UTC), stop.astimezone(UTC)))
            day += timedelta(days=1)
        return out

    def window_containing(self, at: datetime) -> tuple[datetime, datetime] | None:
        for begin, stop in self.intervals(at - timedelta(days=1), at + timedelta(seconds=1)):
            if begin <= at < stop:
                return begin, stop
        return None

    def overlap(self, start: datetime, end: datetime) -> timedelta:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        total = timedelta()
        for begin, stop in self.intervals(start, end):
            total += max(timedelta(), min(stop, end) - max(begin, start))
        return total


@dataclass(frozen=True, slots=True)
class AttentionPolicy:
    reminders_enabled: bool
    quiet: QuietHours
    max_switches_5h: int
    max_switches_week: int

    def __post_init__(self) -> None:
        if self.max_switches_5h < 1 or self.max_switches_week < 1:
            raise ValueError("switch limits must be positive")


class AttentionReason(StrEnum):
    QUIET_HOURS = "quiet_hours"
    SWITCHES_5H = "switches_5h"
    SWITCHES_WEEK = "switches_week"


def segments(events: Iterable[FocusEvent], *, until: datetime) -> list[Segment]:
    streams: dict[str, list[FocusEvent]] = {}
    for event in sorted(events, key=lambda e: e.at):
        streams.setdefault(event.client_id, []).append(event)
    out: list[Segment] = []
    for client_id, stream in streams.items():
        open_span: tuple[int, datetime, datetime] | None = None
        for event in stream:
            if open_span is not None:
                agent_id, start, last_seen = open_span
                stale_end = last_seen + STALE_AFTER
                if event.at > stale_end:
                    _append(out, client_id, agent_id, start, stale_end)
                    open_span = None
                elif event.agent_id == agent_id:
                    open_span = (agent_id, start, event.at)
                    continue
                else:
                    _append(out, client_id, agent_id, start, event.at)
                    open_span = None
            if event.agent_id is not None:
                open_span = (event.agent_id, event.at, event.at)
        if open_span is not None:
            agent_id, start, last_seen = open_span
            _append(out, client_id, agent_id, start, min(until, last_seen + STALE_AFTER))
    out.sort(key=lambda s: (s.start, s.client_id))
    return out


def _append(
    out: list[Segment], client_id: str, agent_id: int, start: datetime, end: datetime
) -> None:
    if end > start:
        out.append(Segment(client_id, agent_id, start, end))


def count_switches(spans: Sequence[Segment], *, since: datetime, until: datetime) -> int:
    before: Segment | None = None
    switches = 0
    for span in sorted(spans, key=lambda s: (s.start, s.client_id)):
        if (
            before is not None
            and since <= span.start < until
            and span.agent_id != before.agent_id
            and span.start - before.end <= SWITCH_GAP
        ):
            switches += 1
        before = span
    return switches


@dataclass(frozen=True, slots=True)
class AttentionSummary:
    switches: int
    segments: int
    glances: int
    view_only_segments: int
    focused_seconds: float
    quiet_seconds: float
    sends: int
    quiet_sends: int

    @property
    def mean_segment_seconds(self) -> float | None:
        return None if self.segments == 0 else self.focused_seconds / self.segments

    @property
    def active(self) -> bool:
        return self.segments > 0 or self.sends > 0


def summarize(
    spans: Sequence[Segment],
    sends: Sequence[UserSend],
    *,
    since: datetime,
    until: datetime,
    quiet: QuietHours,
) -> AttentionSummary:
    inside = [s for s in spans if s.end > since and s.start < until]
    focused = timedelta()
    quiet_time = timedelta()
    glances = 0
    view_only = 0
    for span in inside:
        start, end = max(span.start, since), min(span.end, until)
        focused += end - start
        quiet_time += quiet.overlap(start, end)
        if span.duration < GLANCE:
            glances += 1
        if not any(
            send.agent_id == span.agent_id and span.start <= send.at <= span.end for send in sends
        ):
            view_only += 1
    window_sends = [s for s in sends if since <= s.at < until]
    return AttentionSummary(
        switches=count_switches(spans, since=since, until=until),
        segments=len(inside),
        glances=glances,
        view_only_segments=view_only,
        focused_seconds=focused.total_seconds(),
        quiet_seconds=quiet_time.total_seconds(),
        sends=len(window_sends),
        quiet_sends=sum(1 for s in window_sends if quiet.window_containing(s.at) is not None),
    )


@dataclass(frozen=True, slots=True)
class QuotaState:
    at: datetime
    switches_5h: int
    switches_week: int
    in_quiet_hours: bool
    reasons: tuple[AttentionReason, ...]


def quota_state(
    events: Iterable[FocusEvent], *, now: datetime, policy: AttentionPolicy
) -> QuotaState:
    now = now.astimezone(UTC)
    spans = segments(events, until=now)
    switches_5h = count_switches(spans, since=now - FIVE_HOURS, until=now)
    switches_week = count_switches(spans, since=now - WEEK, until=now)
    in_quiet = policy.quiet.window_containing(now) is not None
    reasons: list[AttentionReason] = []
    if in_quiet:
        reasons.append(AttentionReason.QUIET_HOURS)
    if switches_5h > policy.max_switches_5h:
        reasons.append(AttentionReason.SWITCHES_5H)
    if switches_week > policy.max_switches_week:
        reasons.append(AttentionReason.SWITCHES_WEEK)
    return QuotaState(now, switches_5h, switches_week, in_quiet, tuple(reasons))


@dataclass(frozen=True, slots=True)
class PriorReminder:
    at: datetime
    reasons: frozenset[AttentionReason]


def reasons_to_remind(
    state: QuotaState, prior: Sequence[PriorReminder], *, policy: AttentionPolicy
) -> tuple[AttentionReason, ...]:
    fresh: list[AttentionReason] = []
    for reason in state.reasons:
        since = _reason_since(reason, state.at, policy)
        if not any(reason in p.reasons and p.at >= since for p in prior):
            fresh.append(reason)
    return tuple(fresh)


def _reason_since(reason: AttentionReason, now: datetime, policy: AttentionPolicy) -> datetime:
    match reason:
        case AttentionReason.QUIET_HOURS:
            window = policy.quiet.window_containing(now)
            return now if window is None else window[0]
        case AttentionReason.SWITCHES_5H:
            return now - FIVE_HOURS
        case AttentionReason.SWITCHES_WEEK:
            return now - WEEK
