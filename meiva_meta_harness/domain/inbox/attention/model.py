# meiva:link meiva_meta_harness/domain/inbox/attention/README.md

from __future__ import annotations

from bisect import bisect_left
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from uuid import UUID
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
    "AttentionSummary",
    "FocusEvent",
    "QuietHours",
    "Segment",
    "UserSend",
    "count_switches",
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
    agent_uuid: UUID | None


@dataclass(frozen=True, slots=True)
class UserSend:
    at: datetime
    agent_uuid: UUID


@dataclass(frozen=True, slots=True)
class Segment:
    client_id: str
    agent_uuid: UUID
    start: datetime
    end: datetime

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


@dataclass(frozen=True, slots=True)
class QuietHours:
    start_hour: int
    end_hour: int
    timezone: str | tzinfo | None

    def __post_init__(self) -> None:
        for hour in (self.start_hour, self.end_hour):
            if not 0 <= hour <= 23:
                raise ValueError(f"quiet hour must be within 0..23, got {hour}")
        if isinstance(self.timezone, str):
            _ = ZoneInfo(self.timezone)

    def label(self) -> str:
        return f"{self.start_hour:02d}:00-{self.end_hour:02d}:00"

    def intervals(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
        if self.timezone is None or self.start_hour == self.end_hour or end <= start:
            return []
        zone = ZoneInfo(self.timezone) if isinstance(self.timezone, str) else self.timezone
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

    def overlap(self, start: datetime, end: datetime) -> timedelta:
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        total = timedelta()
        for begin, stop in self.intervals(start, end):
            total += max(timedelta(), min(stop, end) - max(begin, start))
        return total


def segments(events: Iterable[FocusEvent], *, until: datetime) -> list[Segment]:
    streams: dict[str, list[FocusEvent]] = {}
    for event in sorted(events, key=lambda e: e.at):
        streams.setdefault(event.client_id, []).append(event)
    out: list[Segment] = []
    for client_id, stream in streams.items():
        open_span: tuple[UUID, datetime, datetime] | None = None
        for event in stream:
            if open_span is not None:
                agent_uuid, start, last_seen = open_span
                stale_end = last_seen + STALE_AFTER
                if event.at > stale_end:
                    _append(out, client_id, agent_uuid, start, stale_end)
                    open_span = None
                elif event.agent_uuid == agent_uuid:
                    open_span = (agent_uuid, start, event.at)
                    continue
                else:
                    _append(out, client_id, agent_uuid, start, event.at)
                    open_span = None
            if event.agent_uuid is not None:
                open_span = (event.agent_uuid, event.at, event.at)
        if open_span is not None:
            agent_uuid, start, last_seen = open_span
            _append(out, client_id, agent_uuid, start, min(until, last_seen + STALE_AFTER))
    out.sort(key=lambda s: (s.start, s.client_id))
    return out


def _append(
    out: list[Segment], client_id: str, agent_uuid: UUID, start: datetime, end: datetime
) -> None:
    if end > start:
        out.append(Segment(client_id, agent_uuid, start, end))


def count_switches(spans: Sequence[Segment], *, since: datetime, until: datetime) -> int:
    before: Segment | None = None
    switches = 0
    for span in sorted(spans, key=lambda s: (s.start, s.client_id)):
        if (
            before is not None
            and since <= span.start < until
            and span.agent_uuid != before.agent_uuid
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
    sent: dict[UUID, list[datetime]] = {}
    for send in sorted(sends, key=lambda s: s.at):
        sent.setdefault(send.agent_uuid, []).append(send.at)
    for span in inside:
        start, end = max(span.start, since), min(span.end, until)
        focused += end - start
        quiet_time += quiet.overlap(start, end)
        if span.duration < GLANCE:
            glances += 1
        times = sent.get(span.agent_uuid, [])
        first = bisect_left(times, span.start)
        if first == len(times) or times[first] > span.end:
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
    )
