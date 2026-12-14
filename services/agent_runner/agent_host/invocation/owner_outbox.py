# meiva:link docs/history/2026-12-12/node-read-state-outbox.md

from collections.abc import Callable
from dataclasses import dataclass, field
from sqlite3 import Connection
from uuid import UUID

from pydantic import ValidationError

from base.agents.incarnation.identity import parse_agent_uuid
from base.agents.to_user.delivery.read_state import PublicationReadState
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.user_delivery import PublicationReadResult
from base.cluster.authority.peer_contract.publication_read_ack import (
    PublicationReadAck,
    sign_publication_read_ack,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust, PeerContractError
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    ReadStateAction,
    UserOriginScopeError,
    verify_user_origin,
)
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


_ATTEMPT_SCHEMA = """
CREATE TABLE IF NOT EXISTS publication_read_outbox_attempt (
    queue_id INTEGER PRIMARY KEY,
    owner_node TEXT NOT NULL,
    owner_generation INTEGER NOT NULL CHECK (owner_generation >= 0),
    request_digest TEXT NOT NULL,
    ack_digest TEXT
) STRICT
"""


class PublicationOutboxConflictError(ValueError): ...


class PublicationOutboxScopeError(PermissionError): ...


class PublicationOutboxAttemptError(PeerContractError): ...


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


@dataclass(frozen=True, slots=True)
class PublicationReadAttempt:
    queue_id: int
    target_agent: UUID
    owner_node: str
    owner_generation: int
    request_digest: str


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
    _ = conn.execute(_ATTEMPT_SCHEMA)
    if bound is None:
        existing = conn.execute(
            """
            SELECT EXISTS (SELECT 1 FROM publication_read_outbox)
                OR EXISTS (SELECT 1 FROM publication_read_outbox_attempt)
            """
        )
        if object_of(existing.fetchone) != (0,):
            raise PublicationOutboxScopeError("nonempty node outbox has no enrollment binding")
        _ = conn.execute(
            "INSERT INTO publication_read_outbox_scope (singleton, cluster_id, ingress_node) "
            "VALUES (1, ?, ?)",
            scope,
        )


def find_queued_intent(
    conn: Connection, proof: AuthorizedUserOrigin
) -> QueuedPublicationReadState | None:
    request = proof.request
    target = parse_agent_uuid(request.target_agent)
    _initialize_or_require_scope(conn, request.cluster_id, request.ingress_node)
    query = conn.execute(
        """
        SELECT id, target_agent, action, body FROM publication_read_outbox
        WHERE principal = ? AND operation_key = ?
        """,
        (proof.principal, request.operation_key),
    )
    match object_of(query.fetchone):
        case (int() as queue_id, str() as target_value, str() as action, bytes() as body):
            if (target_value, action, body) != (
                str(target),
                ReadStateAction(request.action).value,
                proof.body,
            ):
                raise PublicationOutboxConflictError("operation key belongs to another command")
            return QueuedPublicationReadState(queue_id, target, request.operation_key)
        case None:
            return None
        case _:
            raise RuntimeError("invalid read-state outbox row")


def intent_is_settled(conn: Connection, receipt: QueuedPublicationReadState) -> bool:
    query = conn.execute(
        "SELECT ack_digest FROM publication_read_outbox_attempt WHERE queue_id = ?",
        (receipt.queue_id,),
    )
    match object_of(query.fetchone):
        case (str(),):
            return True
        case None | (None,):
            return False
        case _:
            raise RuntimeError("invalid outbox acknowledgement state")


def enqueue_read_state(conn: Connection, proof: AuthorizedUserOrigin) -> QueuedPublicationReadState:
    existing = find_queued_intent(conn, proof)
    if existing is not None:
        return existing
    request = proof.request
    target = parse_agent_uuid(request.target_agent)
    inserted = conn.execute(
        """
        INSERT INTO publication_read_outbox
            (principal, operation_key, target_agent, action, body)
        VALUES (?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            proof.principal,
            request.operation_key,
            str(target),
            ReadStateAction(request.action).value,
            proof.body,
        ),
    )
    match object_of(inserted.fetchone):
        case (int() as queue_id,):
            return QueuedPublicationReadState(queue_id, target, request.operation_key)
        case _:
            raise RuntimeError("outbox insert did not return its ID")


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
        SELECT queue.id, queue.principal, queue.operation_key, queue.target_agent, queue.action,
               queue.body
        FROM publication_read_outbox AS queue
        LEFT JOIN publication_read_outbox_attempt AS attempt ON attempt.queue_id = queue.id
        WHERE queue.id > ? AND attempt.ack_digest IS NULL
        ORDER BY queue.id LIMIT ?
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


def record_attempt(
    conn: Connection, queue_id: int, proof: AuthorizedUserOrigin, *, request_digest: str
) -> PublicationReadAttempt:
    if type(queue_id) is not int or not 0 < queue_id <= MAX_SEQ:
        raise PublicationOutboxAttemptError("invalid outbox queue ID")
    request = proof.request
    _initialize_or_require_scope(conn, request.cluster_id, request.ingress_node)
    target = parse_agent_uuid(request.target_agent)
    expected = (
        proof.principal,
        request.operation_key,
        str(target),
        ReadStateAction(request.action).value,
        proof.body,
    )
    result = conn.execute(
        """
        SELECT principal, operation_key, target_agent, action, body
        FROM publication_read_outbox WHERE id = ?
        """,
        (queue_id,),
    )
    if object_of(result.fetchone) != expected:
        raise PublicationOutboxAttemptError("outbox attempt does not match the queued command")
    store = conn.execute(
        """
        INSERT INTO publication_read_outbox_attempt
            (queue_id, owner_node, owner_generation, request_digest)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (queue_id) DO UPDATE SET
            owner_node = excluded.owner_node,
            owner_generation = excluded.owner_generation,
            request_digest = excluded.request_digest
        WHERE publication_read_outbox_attempt.ack_digest IS NULL AND (
            excluded.owner_generation > publication_read_outbox_attempt.owner_generation OR (
                excluded.owner_generation = publication_read_outbox_attempt.owner_generation
                AND excluded.owner_node = publication_read_outbox_attempt.owner_node
            )
        )
        """,
        (queue_id, request.audience_node, request.routed_generation, request_digest),
    )
    if store.rowcount != 1:
        raise PublicationOutboxAttemptError("outbox already confirmed or holds a newer attempt")
    return PublicationReadAttempt(
        queue_id, target, request.audience_node, request.routed_generation, request_digest
    )


def settle_attempt(
    conn: Connection,
    attempt: PublicationReadAttempt,
    *,
    cluster_id: str,
    ingress_node: str,
    verified_ack_digest: str,
) -> bool:
    _initialize_or_require_scope(conn, cluster_id, ingress_node)
    key = (
        attempt.queue_id,
        attempt.owner_node,
        attempt.owner_generation,
        attempt.request_digest,
        str(attempt.target_agent),
    )
    result = conn.execute(
        """
        SELECT attempt.ack_digest
        FROM publication_read_outbox_attempt AS attempt
        JOIN publication_read_outbox AS queue ON queue.id = attempt.queue_id
        WHERE attempt.queue_id = ? AND attempt.owner_node = ? AND attempt.owner_generation = ?
            AND attempt.request_digest = ? AND queue.target_agent = ?
        """,
        key,
    )
    match object_of(result.fetchone):
        case (None,):
            logged = conn.execute(
                """
                UPDATE publication_read_outbox_attempt SET ack_digest = ?
                WHERE queue_id = ? AND ack_digest IS NULL
                """,
                (verified_ack_digest, attempt.queue_id),
            )
            return logged.rowcount == 1
        case (str() as digest,):
            return digest == verified_ack_digest
        case None:
            return False
        case _:
            raise RuntimeError("invalid outbox acknowledgement state")


def validate_publication_read_result(raw: bytes) -> None:
    try:
        result = PublicationReadResult.model_validate_json(raw, strict=True)
    except ValidationError as exc:
        raise PublicationOutboxAttemptError("invalid committed publication read result") from exc
    if not 0 <= result.seen_id <= MAX_SEQ or result.model_dump_json().encode("utf-8") != raw:
        raise PublicationOutboxAttemptError("publication read result is not canonical")


def sign_committed_publication_read_state(
    proof: AuthorizedUserOrigin,
    committed: PublicationReadState,
    *,
    sign: Callable[[bytes], bytes],
) -> tuple[PublicationReadAck, bytes]:
    revision = committed.manual_unread_revision
    result = (
        PublicationReadResult(
            seen_id=committed.seen_id,
            manual_unread_revision=None if revision is None else str(revision),
        )
        .model_dump_json()
        .encode("utf-8")
    )
    return sign_publication_read_ack(proof, result, sign=sign), result


def verify_local_outbox_origin(
    trust: ClusterTrust, proof: AuthorizedUserOrigin, *, ingress_node: str
) -> AuthorizedUserOrigin:
    request = proof.request
    if request.ingress_node != ingress_node:
        raise UserOriginScopeError("outbox commands must originate at this node")
    return verify_user_origin(
        trust,
        request,
        local_node=request.audience_node,
        target_agent=request.target_agent,
        action=request.action,
        body=proof.body,
    )
