"""The timeline notes of a session that could not open, and of one that could not close."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection

from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineItemKind,
    TimelineItemStatus,
)
from base.host.boundary.untyped import object_of
from base.lm.harness.session.failure import (
    HarnessConfigurationError,
    HarnessStartError,
    HarnessStillRunningError,
)
from mmhr.agent_host.invocation.projected_turn import mask_keys
from mmhr.agent_host.invocation.settlement.timeline_display import (
    show_notice,
    storable,
)
from mmhr.domain.timeline.v4_store import TimelineItemWrite

from .stop_note import MAX_STOP_NOTES_IN_A_ROW


def _text(error: Exception) -> str:
    if isinstance(error, HarnessConfigurationError):
        return (
            f"The session could not start: {error}. Queued messages wait. After fixing the "
            "cause, restart the host; or change this Agent's model or harness."
        )
    if isinstance(error, HarnessStillRunningError):
        pids = ", ".join(str(pid) for pid in error.pids)
        return (
            f"The Agent's old harness process is still running (PID {pids}) and could not be "
            "stopped. The host keeps checking for it to exit. Queued messages wait until the "
            "session can be recovered."
        )
    if isinstance(error, HarnessStartError):
        code = "" if error.exit_code is None else f" (exit code {error.exit_code})"
        what = f"The Agent's harness ({error.harness}) could not start{code}."
    else:
        what = (
            "The host could not prepare the message for the Agent "
            f"({mask_keys(f'{type(error).__name__}: {error}')})."
        )
    return (
        f"{what} It tried {MAX_STOP_NOTES_IN_A_ROW + 1} times. host.jsonl on this machine has the "
        "reason. Queued messages wait. After fixing the cause, send a message: it starts new tries "
        "and is delivered with the queued ones."
    )


def record_unfinished_close(conn: Connection, error: Exception, began: str, at: datetime) -> bool:
    """Say why the Agent gets nothing: the session whose close `began` does not end.

    Returns whether the timeline shows it."""
    if isinstance(error, HarnessStillRunningError):
        pids = ", ".join(str(pid) for pid in error.pids)
        reason = f"its harness process is still running (PID {pids})"
    else:
        reason = mask_keys(f"{type(error).__name__}: {error}")
    return _write_failure(
        conn,
        f"session-not-closed:{began}",
        f"The Agent's session could not be closed ({reason}). The host tried "
        f"{MAX_STOP_NOTES_IN_A_ROW + 1} times and keeps trying, at least once a minute. "
        "host.jsonl on this machine has the reason. Queued messages wait until the session is "
        "closed.",
        at,
    )


def record_session_refusal(conn: Connection, error: Exception, at: datetime) -> None:
    """Say why the queued input waits. A host restart that meets the same refusal before new
    input arrives updates the note it left."""
    match object_of(conn.execute("SELECT COALESCE(MAX(id), 0) FROM host_inbox").fetchone):
        case (int() as latest,):
            pass
        case _:
            raise ValueError("Invalid inbox high-water mark")
    key = sha256(storable(f"{latest}:{error}").encode()).hexdigest()
    _ = _write_failure(conn, f"session-refused:{key}", _text(error), at)


def _write_failure(conn: Connection, item_id: str, payload: str, at: datetime) -> bool:
    return show_notice(
        conn,
        TimelineItemWrite(
            item_id=item_id,
            kind=TimelineItemKind.SYSTEM_NOTE,
            status=TimelineItemStatus.FAILED,
            note_type="platform_notice",
            source="status:failed",
            show_timestamp=True,
            payload=payload,
            created_at=at.isoformat(),
        ),
    )
