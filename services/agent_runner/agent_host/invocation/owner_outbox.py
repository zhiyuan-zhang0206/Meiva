# meiva:link docs/history/2026-12-12/node-read-state-outbox.md

from dataclasses import dataclass, field
from sqlite3 import Connection
from uuid import UUID

from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.user_origin import AuthorizedUserOrigin, ReadStateAction
from base.host.boundary.untyped import object_of, object_sequence

_SCOPE_SCHEMA = """
CREATE TABLE IF NOT EXISTS publication_read_outbox_scope (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cluster_id TEXT NOT NULL,
    ingress_node TEXT NOT NULL
) STRICT
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS publication_read_outbox (
    id INTEGER PRIMARY KEY,
    principal TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    target_agent TEXT NOT NULL,
    action TEXT NOT NULL,
    body BLOB NOT NULL,
    UNIQUE (principal, operation_key)
) STRICT
"""


class PublicationOutboxConflictError(ValueError): ...


class PublicationOutboxScopeError(PermissionError): ...


@dataclass(frozen=True, slots=True)
class QueuedPublicationReadState:
    queue_id: int
    target_agent: UUID
    operation_key: str


@dataclass(frozen=True, slots=True)
class PendingPublicationReadState:
    receipt: QueuedPublicationReadState
    principal: str
    action: ReadStateAction
    body: bytes = field(repr=False)


def _initialize_or_require_scope(conn: Connection, cluster_id: str, ingress_node: str) -> None:
    if not conn.in_transaction:
        raise RuntimeError("outbox scope must be checked in the node transaction")
    _ = conn.execute(_SCOPE_SCHEMA)
    query = conn.execute(
        "SELECT cluster_id, ingress_node FROM publication_read_outbox_scope WHERE singleton = 1"
    )
    scope = (cluster_id, ingress_node)
    bound = object_of(query.fetchone)
    if bound is not None and bound != scope:
        raise PublicationOutboxScopeError("node outbox belongs to a different enrollment")
    _ = conn.execute(_SCHEMA)
    if bound is None:
        existing = conn.execute("SELECT 1 FROM publication_read_outbox LIMIT 1")
        if object_of(existing.fetchone) is not None:
            raise PublicationOutboxScopeError("nonempty node outbox has no enrollment binding")
        _ = conn.execute(
            "INSERT INTO publication_read_outbox_scope (singleton, cluster_id, ingress_node) "
            "VALUES (1, ?, ?)",
            scope,
        )


def enqueue_read_state(conn: Connection, proof: AuthorizedUserOrigin) -> QueuedPublicationReadState:
    request = proof.request
    target = parse_agent_uuid(request.target_agent)
    principal = proof.principal
    key = request.operation_key
    command = (str(target), ReadStateAction(request.action).value, proof.body)
    _initialize_or_require_scope(conn, request.cluster_id, request.ingress_node)
    existing = conn.execute(
        """
        SELECT id, target_agent, action, body FROM publication_read_outbox
        WHERE principal = ? AND operation_key = ?
        """,
        (principal, key),
    )
    match object_of(existing.fetchone):
        case (int() as queue_id, str() as target_value, str() as action, bytes() as body):
            if (target_value, action, body) != command:
                raise PublicationOutboxConflictError("operation key belongs to another command")
        case None:
            inserted = conn.execute(
                """
                INSERT INTO publication_read_outbox
                    (principal, operation_key, target_agent, action, body)
                VALUES (?, ?, ?, ?, ?)
                RETURNING id
                """,
                (principal, key, *command),
            )
            match object_of(inserted.fetchone):
                case (int() as queue_id,):
                    pass
                case _:
                    raise RuntimeError("outbox insert did not return its ID")
        case _:
            raise RuntimeError("invalid read-state outbox row")
    return QueuedPublicationReadState(queue_id, target, key)


def read_pending(
    conn: Connection, *, cluster_id: str, ingress_node: str, after_id: int, limit: int
) -> list[PendingPublicationReadState]:
    if (
        type(after_id) is not int
        or not 0 <= after_id <= MAX_SEQ
        or type(limit) is not int
        or not 0 < limit <= MAX_SEQ
    ):
        raise ValueError("invalid read-state outbox page")
    _initialize_or_require_scope(conn, cluster_id, ingress_node)
    query = conn.execute(
        """
        SELECT id, principal, operation_key, target_agent, action, body
        FROM publication_read_outbox
        WHERE id > ?
        ORDER BY id LIMIT ?
        """,
        (after_id, limit),
    )
    pending: list[PendingPublicationReadState] = []
    for row in object_sequence(query.fetchall()):
        match row:
            case (
                int() as queue_id,
                str() as principal,
                str() as key,
                str() as target,
                str() as action,
                bytes() as body,
            ):
                receipt = QueuedPublicationReadState(queue_id, parse_agent_uuid(target), key)
                pending.append(
                    PendingPublicationReadState(receipt, principal, ReadStateAction(action), body)
                )
            case _:
                raise RuntimeError("invalid read-state outbox row")
    return pending
