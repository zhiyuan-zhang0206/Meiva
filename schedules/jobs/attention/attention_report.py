# meiva:note
# The hourly attention report reads the host runtime's own attention data: the focus spans in
# `state/host.db` and the operator's chat sends in `turn-activity.sqlite3`, both under the home the
# schedule runs in. Those are the tables the host's status summary reads, through the same readers,
# so the report and the summary count one way. A home with no host database has no attention data
# to report; a host with no send log reports its focus with no sends, as the summary does.
# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from base.agents.inbox.attention.host_store import read_host_focus_events, read_host_user_sends
from base.agents.inbox.attention.model import BASELINE_DAYS, WEEK, FocusEvent, QuietHours, UserSend
from base.agents.inbox.attention.texts import hourly_report, local_midnight
from base.db.sqlite.write import read_transaction

__all__ = ["PROCESS_NAME", "AttentionData", "read_host_attention", "report_round"]

PROCESS_NAME = "attention-report"

_READ_TIMEOUT_S = 5.0

type AttentionData = tuple[Sequence[FocusEvent], Sequence[UserSend]]


def read_host_attention(home: Path, *, since: datetime, until: datetime) -> AttentionData | None:
    host_db = home / "state" / "host.db"
    if not host_db.is_file():
        return None
    with read_transaction(host_db, timeout_s=_READ_TIMEOUT_S) as conn:
        events = read_host_focus_events(conn, since=since, until=until)
    turn_db = home / "turn-activity.sqlite3"
    if not turn_db.is_file():
        return events, []
    with read_transaction(turn_db, timeout_s=_READ_TIMEOUT_S) as conn:
        sends = read_host_user_sends(conn, since=since, until=until)
    return events, sends


def report_round(
    *,
    now: datetime,
    quiet: QuietHours,
    recipients: Sequence[int],
    read: Callable[[datetime, datetime], AttentionData | None],
    send: Callable[[int, str], object],
) -> str:
    if not recipients:
        return "no report recipients configured (MEIVA_ATTENTION_REPORT_AGENTS); nothing sent"
    timezone = quiet.timezone
    if timezone is None:
        return "no time zone configured (MEIVA_TIMEZONE); nothing sent"
    since = min(
        now.astimezone(UTC) - WEEK,
        local_midnight(now, timezone) - timedelta(days=BASELINE_DAYS),
    )
    data = read(since, now)
    if data is None:
        return "no host attention database in this home; nothing sent"
    events, sends = data
    text = hourly_report(events, sends, now=now, quiet=quiet)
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
