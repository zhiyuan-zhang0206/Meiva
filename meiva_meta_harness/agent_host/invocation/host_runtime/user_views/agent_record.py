"""What one Agent's `agent.db` says about its row in the user's Agent list."""

from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError

from base.api_contracts.conversation.live_chat import ActiveSchedule, ChatViewState
from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.agent_host.invocation.directory_activity import read_last_activity
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_label import (
    LabelOverride,
    read_label_override,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_user_choice,
    shown_to_user,
)
from meiva_meta_harness.agent_host.invocation.host_schedules.store import read_schedules
from meiva_meta_harness.domain.to_user.delivery.read_state import read_state
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import latest_publication_seq
from meiva_meta_harness.domain.to_user.questions import open_question_ids


@dataclass(frozen=True, slots=True)
class AgentRecord:
    """Read once per change of the database; everything else in a row is read every time."""

    choice: bool | None
    seen_seq: int
    manual_unread: int | None
    latest_seq: int
    questions: tuple[int, ...]
    label: LabelOverride | None
    schedules: tuple[ActiveSchedule, ...] | None
    """The enabled ones."""
    schedules_digest: str
    """Of every schedule, enabled or not."""
    last_activity: datetime | None
    attached: AttachedRunStatus | None
    """The attached session's last report; None for an Agent this Host runs."""

    def chat_view(self, *, born_displayed: bool) -> ChatViewState:
        hidden = not shown_to_user(born_displayed=born_displayed, choice=self.choice)
        return ChatViewState(
            hidden=hidden,
            unread=self.manual_unread is not None or self.latest_seq > self.seen_seq,
            seen_seq=str(self.seen_seq),
            manual_unread_revision=(
                None if self.manual_unread is None else str(self.manual_unread)
            ),
            has_open_question=bool(self.questions),
        )

    def label_or(self, birth: str | None) -> str | None:
        return birth if self.label is None else self.label.label


def _read_schedules(conn: Connection) -> tuple[tuple[ActiveSchedule, ...] | None, str]:
    try:
        rows = read_schedules(conn)
    except (SQLiteError, ValueError):
        return None, ""
    digest = "" if not rows else sha256(repr(rows).encode()).hexdigest()
    enabled = tuple(
        ActiveSchedule(
            id=row.id,
            external_id=None,
            source="platform",
            name=row.name,
            status="scheduled",
            trigger_kind=row.trigger.kind,
            cron_expr=row.trigger.cron_expr,
            interval_seconds=row.trigger.interval_seconds,
            run_at=row.trigger.run_at,
            timezone=row.trigger.timezone,
            next_launch_at=row.next_fire_at,
        )
        for row in rows
        if row.enabled
    )
    return (enabled if rows else None), digest


def read_record(conn: Connection, attached: AttachedRunStatus | None) -> AgentRecord:
    attention = read_state(conn)
    schedules, digest = _read_schedules(conn)
    return AgentRecord(
        choice=read_user_choice(conn),
        seen_seq=attention.seen_seq,
        manual_unread=attention.manual_unread_revision,
        latest_seq=latest_publication_seq(conn),
        questions=tuple(open_question_ids(conn)),
        label=read_label_override(conn),
        schedules=schedules,
        schedules_digest=digest,
        last_activity=read_last_activity(conn),
        attached=attached,
    )
