"""The timeline note of a session the harness refused to open."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from sqlite3 import Connection

from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4


def record_session_refusal(conn: Connection, error: str, at: datetime) -> None:
    """Say why the queued input waits. A host restart that meets the same refusal before new
    input arrives updates the note it left."""
    match object_of(conn.execute("SELECT COALESCE(MAX(id), 0) FROM host_inbox").fetchone):
        case (int() as latest,):
            pass
        case _:
            raise ValueError("Invalid inbox high-water mark")
    key = sha256(f"{latest}:{error}".encode()).hexdigest()
    _ = TimelineStoreV4().upsert_item(
        conn,
        TimelineItemWrite(
            item_id=f"session-refused:{key}",
            kind=TimelineItemKind.SYSTEM_NOTE,
            status=TimelineItemStatus.FAILED,
            note_type="platform_notice",
            source="status:failed",
            show_timestamp=True,
            payload=(
                f"The session could not start: {error}. Queued messages wait. After fixing the "
                "cause, restart the host; or change this Agent's model or harness."
            ),
            created_at=at.isoformat(),
        ),
    )
