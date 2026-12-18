# meiva:link services/agent_runner/agent_host/lifecycle/docs/host-local.md
"""The operator-facing detail of a failed host turn, kept beside its closed `failure_reason`.

`failure_reason` is a closed vocabulary the journal's CHECK constraint and the web view branch on.
The detail is free text that says what to fix (for example which model credential is missing), so
it lives in its own table keyed by the turn and never widens that vocabulary.
"""

from dataclasses import replace
from sqlite3 import Connection

from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnRecord

_SCHEMA = """
CREATE TABLE IF NOT EXISTS host_turn_failure_details (
    inbox_id INTEGER PRIMARY KEY REFERENCES host_turns(inbox_id),
    detail TEXT NOT NULL CHECK (length(detail) > 0)
) STRICT
"""


def record_failure_detail(conn: Connection, record: HostTurnRecord) -> None:
    if record.failure_detail is None:
        return
    _ = conn.execute(_SCHEMA)
    _ = conn.execute(
        "INSERT INTO host_turn_failure_details (inbox_id, detail) VALUES (?, ?) "
        "ON CONFLICT(inbox_id) DO UPDATE SET detail = excluded.detail",
        (record.inbox_id, record.failure_detail),
    )


def with_failure_detail(conn: Connection, record: HostTurnRecord) -> HostTurnRecord:
    if object_of(
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_turn_failure_details'"
        ).fetchone
    ) != (1,):
        return record
    match object_of(
        conn.execute(
            "SELECT detail FROM host_turn_failure_details WHERE inbox_id = ?", (record.inbox_id,)
        ).fetchone
    ):
        case (str() as detail,):
            return replace(record, failure_detail=detail)
        case _:
            return replace(record, failure_detail=None)
