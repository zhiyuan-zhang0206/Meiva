from hashlib import sha256
from sqlite3 import Connection
from uuid import UUID

from base.agents.inbox.host_write import OperationKeyConflictError
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of

from .agent_call_wire import Selection


def interrupt_intent(
    conn: Connection, key: str, target: UUID, message: str, *, selection: Selection | None = None
) -> Selection | None:
    digest = sha256(message.encode()).hexdigest()
    if selection is not None:
        _ = migrate_agent_db(conn)
        _ = conn.execute("""
            CREATE TABLE IF NOT EXISTS host_interrupt_intents (
                operation_key TEXT PRIMARY KEY,
                target TEXT NOT NULL,
                digest TEXT NOT NULL,
                generation INTEGER NOT NULL,
                inbox_id INTEGER
            ) STRICT
            """)
        _ = conn.execute(
            "INSERT INTO host_interrupt_intents "
            "(operation_key, target, digest, generation, inbox_id) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(operation_key) DO NOTHING",
            (key, str(target), digest, selection.generation, selection.inbox_id),
        )
    elif (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='host_interrupt_intents'"
        ).fetchone()
        is None
    ):
        return None
    row = object_of(
        conn.execute(
            "SELECT target, digest, generation, inbox_id FROM host_interrupt_intents WHERE operation_key=?",
            (key,),
        ).fetchone
    )
    match row:
        case None:
            return None
        case (
            str() as bound_target,
            str() as bound_digest,
            int() as generation,
            (int() | None) as inbox_id,
        ):
            if (bound_target, bound_digest) != (str(target), digest):
                raise OperationKeyConflictError(
                    "Agent interruption operation has a different target or reason"
                )
            return Selection.model_validate({"generation": generation, "inbox_id": inbox_id})
        case _:
            raise ValueError("Agent interruption intent is invalid")
