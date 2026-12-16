# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from statistics import median
from zoneinfo import ZoneInfo

from base.agents.inbox.attention.model import (
    BASELINE_DAYS,
    FIVE_HOURS,
    GLANCE,
    REPORT_WINDOW,
    WEEK,
    AttentionSummary,
    FocusEvent,
    QuietHours,
    UserSend,
    count_switches,
    segments,
    summarize,
)

__all__ = ["SwitchCounts", "hourly_report", "local_midnight", "report_text"]


@dataclass(frozen=True, slots=True)
class SwitchCounts:
    last_5h: int
    last_week: int


def hourly_report(
    events: Sequence[FocusEvent],
    sends: Sequence[UserSend],
    *,
    now: datetime,
    quiet: QuietHours,
) -> str | None:
    timezone = quiet.timezone
    if timezone is None:
        return None
    now = now.astimezone(UTC)
    spans = segments(events, until=now)
    last_hour = summarize(spans, sends, since=now - REPORT_WINDOW, until=now, quiet=quiet)
    if not last_hour.active:
        return None
    zone = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    midnight = local_midnight(now, timezone)
    today = summarize(spans, sends, since=midnight, until=now, quiet=quiet)
    previous_days = [
        count_switches(
            spans,
            since=midnight - timedelta(days=day),
            until=midnight - timedelta(days=day - 1),
        )
        for day in range(1, BASELINE_DAYS + 1)
    ]
    return report_text(
        local=now.astimezone(zone),
        quiet=quiet,
        last_hour=last_hour,
        today=today,
        switches=SwitchCounts(
            last_5h=count_switches(spans, since=now - FIVE_HOURS, until=now),
            last_week=count_switches(spans, since=now - WEEK, until=now),
        ),
        previous_days_switches=previous_days,
    )


def local_midnight(now: datetime, timezone: str | tzinfo) -> datetime:
    zone = ZoneInfo(timezone) if isinstance(timezone, str) else timezone
    local = now.astimezone(zone)
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def report_text(
    *,
    local: datetime,
    quiet: QuietHours,
    last_hour: AttentionSummary,
    today: AttentionSummary,
    switches: SwitchCounts,
    previous_days_switches: Sequence[int],
) -> str:
    lines = [
        f"Attention report, {local:%Y-%m-%d %H:%M} ({local.tzinfo}). Platform-derived "
        "facts about the user's console use; decide yourself whether and how to act, and do not "
        "relay this report to the user verbatim.",
        f"- Last hour: {_summary_line(last_hour)}.",
        f"- Today so far: {_summary_line(today)}; "
        f"{_minutes(today.quiet_seconds)} in quiet hours ({quiet.label()}).",
        f"- Switches: {switches.last_5h} in the last 5 hours, {switches.last_week} in the last 7 days.",
    ]
    if previous_days_switches:
        lines.append(
            f"- Previous {len(previous_days_switches)} days: median "
            f"{median(previous_days_switches):g} switches a day."
        )
    return "\n".join(lines)


def _summary_line(summary: AttentionSummary) -> str:
    mean = summary.mean_segment_seconds
    mean_text = "n/a" if mean is None else _minutes(mean)
    return (
        f"{summary.switches} switches, {summary.segments} looks ({summary.glances} under "
        f"{int(GLANCE.total_seconds())}s, {summary.view_only_segments} without a message), "
        f"{_minutes(summary.focused_seconds)} looking, mean look {mean_text}, "
        f"{summary.sends} messages sent"
    )


def _minutes(seconds: float) -> str:
    return f"{seconds / 60:.1f} min"
