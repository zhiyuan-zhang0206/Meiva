from sqlite3 import Connection
from uuid import UUID

from base.agents.incarnation.identity import parse_agent_uuid
from base.host.boundary.untyped import object_of


def record_claude_resume(conn: Connection, *, agent: UUID, binding_id: UUID) -> None:
    agent = parse_agent_uuid(agent)
    _require_transaction(conn)
    _require_claude_binding(conn, binding_id)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS owner_resume_provider (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            agent_uuid TEXT NOT NULL,
            binding_id TEXT NOT NULL
        ) STRICT
    """)
    selected = read_claude_resume(conn, agent=agent)
    if selected is None:
        _ = conn.execute(
            "INSERT INTO owner_resume_provider (singleton, agent_uuid, binding_id) VALUES (1, ?, ?)",
            (str(agent), str(binding_id)),
        )
    elif selected != binding_id:
        raise ValueError("agent already has a different selected Claude resume binding")


def read_claude_resume(conn: Connection, *, agent: UUID) -> UUID | None:
    agent = parse_agent_uuid(agent)
    _require_transaction(conn)
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_resume_provider'"
    )
    if table.fetchone() is None:
        return None
    row = conn.execute("SELECT agent_uuid, binding_id FROM owner_resume_provider WHERE singleton=1")
    match object_of(row.fetchone):
        case None:
            return None
        case (str() as stored_agent, str() as binding) if stored_agent == str(agent):
            binding_id = UUID(binding)
            if str(binding_id) != binding:
                raise ValueError("stored Claude resume binding ID must be canonical")
            _require_claude_binding(conn, binding_id)
            return binding_id
        case _:
            raise ValueError("stored Claude resume binding belongs to another agent")


def _require_transaction(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("Claude resume selection requires an open agent database transaction")


def _require_claude_binding(conn: Connection, binding_id: UUID) -> None:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'provider_record_bindings'"
    )
    if table.fetchone() is not None:
        row = conn.execute(
            "SELECT harness FROM provider_record_bindings WHERE binding_id=?", (str(binding_id),)
        )
        if object_of(row.fetchone) == ("claude_code",):
            return
    raise ValueError("selected Claude resume binding is missing or belongs to another harness")
