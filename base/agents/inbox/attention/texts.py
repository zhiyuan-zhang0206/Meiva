# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from statistics import median
from zoneinfo import ZoneInfo

from base.agents.inbox.attention.model import (
    BASELINE_DAYS,
    GLANCE,
    REPORT_WINDOW,
    AttentionPolicy,
    AttentionReason,
    AttentionSummary,
    FocusEvent,
    QuotaState,
    UserSend,
    count_switches,
    quota_state,
    segments,
    summarize,
)

__all__ = ["hourly_report", "local_midnight", "reminder_note", "report_text"]


def reminder_note(state: QuotaState, policy: AttentionPolicy) -> str:
    facts: list[str] = []
    advice: list[str] = []
    if AttentionReason.QUIET_HOURS in state.reasons and policy.quiet.timezone is not None:
        local = state.at.astimezone(ZoneInfo(policy.quiet.timezone))
        facts.append(
            f"it is {local:%H:%M} for the user, inside the quiet hours they set "
            f"({policy.quiet.label()})"
        )
        advice.append(
            "offer to capture what they want to keep (a note, a task for tomorrow) instead of "
            "opening deep new lines of thought tonight"
        )
    if AttentionReason.SWITCHES_5H in state.reasons:
        facts.append(
            f"they moved between agents {state.switches_5h} times in the last 5 hours "
            f"(their limit is {policy.max_switches_5h})"
        )
    if AttentionReason.SWITCHES_WEEK in state.reasons:
        facts.append(
            f"they moved between agents {state.switches_week} times in the last 7 days "
            f"(their limit is {policy.max_switches_week})"
        )
    if (
        AttentionReason.SWITCHES_5H in state.reasons
        or AttentionReason.SWITCHES_WEEK in state.reasons
    ):
        advice.append(
            "keep your reply short, say plainly what does not need their attention, and suggest "
            "finishing or parking one thread before opening another"
        )
    return (
        "Attention check from the platform (derived from the user's own console use; not a "
        f"message from the user): {'; '.join(facts)}. Answer their message as usual, and once in "
        f"this reply, briefly and without lecturing, {' and '.join(advice)}. Do not repeat the "
        "suggestion in later replies unless they bring it up."
    )


def hourly_report(
    events: Sequence[FocusEvent],
    sends: Sequence[UserSend],
    *,
    now: datetime,
    policy: AttentionPolicy,
) -> str | None:
    timezone = policy.quiet.timezone
    if timezone is None:
        return None
    now = now.astimezone(UTC)
    spans = segments(events, until=now)
    last_hour = summarize(spans, sends, since=now - REPORT_WINDOW, until=now, quiet=policy.quiet)
    if not last_hour.active:
        return None
    midnight = local_midnight(now, timezone)
    today = summarize(spans, sends, since=midnight, until=now, quiet=policy.quiet)
    previous_days = [
        count_switches(
            spans,
            since=midnight - timedelta(days=day),
            until=midnight - timedelta(days=day - 1),
        )
        for day in range(1, BASELINE_DAYS + 1)
    ]
    return report_text(
        local=now.astimezone(ZoneInfo(timezone)),
        policy=policy,
        last_hour=last_hour,
        today=today,
        state=quota_state(events, now=now, policy=policy),
        previous_days_switches=previous_days,
    )


def local_midnight(now: datetime, timezone: str) -> datetime:
    local = now.astimezone(ZoneInfo(timezone))
    return local.replace(hour=0, minute=0, second=0, microsecond=0)


def report_text(
    *,
    local: datetime,
    policy: AttentionPolicy,
    last_hour: AttentionSummary,
    today: AttentionSummary,
    state: QuotaState,
    previous_days_switches: Sequence[int],
) -> str:
    over = ", ".join(r.value for r in state.reasons) or "none"
    lines = [
        f"Attention report, {local:%Y-%m-%d %H:%M} ({local.tzinfo}). Platform-derived "
        "facts about the user's console use; decide yourself whether and how to act, and do not "
        "relay this report to the user verbatim.",
        f"- Last hour: {_summary_line(last_hour)}.",
        f"- Today so far: {_summary_line(today)}; "
        f"{_minutes(today.quiet_seconds)} in quiet hours ({policy.quiet.label()}).",
        f"- Switches: {state.switches_5h} in the last 5 hours (limit {policy.max_switches_5h}), "
        f"{state.switches_week} in the last 7 days (limit {policy.max_switches_week}).",
    ]
    if previous_days_switches:
        lines.append(
            f"- Previous {len(previous_days_switches)} days: median "
            f"{median(previous_days_switches):g} switches a day."
        )
    lines.append(f"- Past quota now: {over}.")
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
