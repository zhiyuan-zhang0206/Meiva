from sqlite3 import Connection
from uuid import UUID

from base.agents.history.runtime_locators import RecordHarness
from base.agents.incarnation.identity import parse_agent_uuid
from base.db.sqlite.agent_migration import migrate_agent_db
from base.host.boundary.untyped import object_of


def record_claude_resume(conn: Connection, *, agent: UUID, binding_id: UUID) -> None:
    record_provider_resume(conn, agent=agent, binding_id=binding_id, harness="claude_code")


def record_provider_resume(
    conn: Connection,
    *,
    agent: UUID,
    binding_id: UUID,
    harness: RecordHarness,
    legacy_agent_id: int | None = None,
    legacy_epoch: int | None = None,
) -> None:
    agent = parse_agent_uuid(agent)
    _require_transaction(conn)
    stored_harness, legacy_id, epoch = _binding_identity(conn, binding_id)
    if harness != stored_harness:
        raise ValueError("selected resume binding belongs to another harness")
    if harness != "claude_code" and (legacy_agent_id, legacy_epoch) != (legacy_id, epoch):
        raise ValueError(
            f"selected {harness} resume binding belongs to another legacy agent or epoch"
        )
    _ = migrate_agent_db(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS host_resume_provider (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            agent_uuid TEXT NOT NULL,
            binding_id TEXT NOT NULL
        ) STRICT
    """)
    selected = read_provider_resume(conn, agent=agent)
    if selected is None:
        _ = conn.execute(
            "INSERT INTO host_resume_provider (singleton, agent_uuid, binding_id) VALUES (1, ?, ?)",
            (str(agent), str(binding_id)),
        )
    elif selected != binding_id:
        raise ValueError("agent already has a different selected provider resume binding")


def read_claude_resume(conn: Connection, *, agent: UUID) -> UUID | None:
    binding_id = read_provider_resume(conn, agent=agent)
    if binding_id is not None and _binding_identity(conn, binding_id)[0] != "claude_code":
        raise ValueError("selected resume binding belongs to another harness")
    return binding_id


def read_provider_resume(conn: Connection, *, agent: UUID) -> UUID | None:
    agent = parse_agent_uuid(agent)
    _require_transaction(conn)
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'host_resume_provider'"
    )
    if table.fetchone() is None:
        return None
    row = conn.execute("SELECT agent_uuid, binding_id FROM host_resume_provider WHERE singleton=1")
    match object_of(row.fetchone):
        case None:
            return None
        case (str() as stored_agent, str() as binding) if stored_agent == str(agent):
            binding_id = UUID(binding)
            if str(binding_id) != binding:
                raise ValueError("stored resume binding ID must be canonical")
            _ = _binding_identity(conn, binding_id)
            return binding_id
        case _:
            raise ValueError("stored resume binding belongs to another agent")


def _require_transaction(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("provider resume selection requires an open agent database transaction")


def _binding_identity(conn: Connection, binding_id: UUID) -> tuple[str, int, int]:
    table = conn.execute(
        "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'provider_record_bindings'"
    )
    if table.fetchone() is not None:
        row = conn.execute(
            "SELECT harness, agent_id, epoch FROM provider_record_bindings WHERE binding_id=?",
            (str(binding_id),),
        )
        match object_of(row.fetchone):
            case (str() as harness, int() as legacy_id, int() as epoch):
                if harness in ("claude_code", "codex", "antigravity"):
                    return harness, legacy_id, epoch
            case _:
                pass
    raise ValueError("selected provider resume binding is missing or belongs to another harness")
