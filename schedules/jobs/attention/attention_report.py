# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime, timedelta

import psycopg

from base.agents.inbox.attention.model import BASELINE_DAYS, WEEK, AttentionPolicy
from base.agents.inbox.attention.texts import hourly_report, local_midnight
from base.agents.inbox.attention.store import read_focus_events, read_user_sends

__all__ = ["PROCESS_NAME", "report_round"]

PROCESS_NAME = "attention-report"


def report_round(
    *,
    now: datetime,
    policy: AttentionPolicy,
    recipients: Sequence[int],
    connect: Callable[[], AbstractContextManager[psycopg.Connection]],
    send: Callable[[int, str], object],
) -> str:
    if not recipients:
        return "no report recipients configured (MEIVA_ATTENTION_REPORT_AGENTS); nothing sent"
    timezone = policy.quiet.timezone
    if timezone is None:
        return "no time zone configured (MEIVA_TIMEZONE); nothing sent"
    since = min(
        now.astimezone(UTC) - WEEK,
        local_midnight(now, timezone) - timedelta(days=BASELINE_DAYS),
    )
    with connect() as conn:
        events = read_focus_events(conn, since=since, until=now)
        sends = read_user_sends(conn, since=since, until=now)
    text = hourly_report(events, sends, now=now, policy=policy)
    if text is None:
        return "no attention activity in the last hour; nothing sent"
    failed: list[str] = []
    for agent_id in recipients:
        try:
            _ = send(agent_id, text)
        except Exception as exc:
            failed.append(f"agent {agent_id}: {exc}")
    if failed:
        raise RuntimeError("attention report not delivered to " + "; ".join(failed))
    return f"attention report sent to {', '.join(str(a) for a in recipients)}"
