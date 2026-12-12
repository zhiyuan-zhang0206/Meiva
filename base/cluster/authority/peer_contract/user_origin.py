# meiva:link base/cluster/docs/peer-contract.md

import json
from dataclasses import InitVar, dataclass, field
from enum import StrEnum
from typing import Final
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from base.api_contracts.idempotency import validate_idempotency_key
from base.api_contracts.runtime_event import MAX_SEQ, ConfirmedSeq
from base.cluster.authority.peer_contract.trust import (
    ED25519_SIGNATURE_BYTES,
    ClusterTrust,
    InvalidSignatureError,
    PeerContractError,
    StaleMembershipError,
    WrongClusterError,
    body_digest,
    canonical_json,
    check_signature,
)
from base.host.boundary.untyped import object_of

__all__ = [
    "AuthorizedUserOrigin",
    "ReadStateAction",
    "UserOriginRequest",
    "UserOriginScopeError",
    "canonical_read_state_body",
    "user_origin_attempt_digest",
    "verify_user_origin",
]

_DOMAIN: Final = "meiva.user-message-read-state.v1"
_VERIFIED: Final = object()
_CONFIRMED_REVISION: TypeAdapter[str] = TypeAdapter(ConfirmedSeq)


class ReadStateAction(StrEnum):
    ADVANCE_SEEN = "advance_seen"
    MARK = "mark"
    CLEAR = "clear"


class UserOriginScopeError(PeerContractError): ...


@dataclass(frozen=True, slots=True)
class UserOriginRequest:
    cluster_id: str
    ingress_node: str
    audience_node: str
    principal_kind: str
    principal_subject: str
    target_agent: UUID
    routed_generation: int
    action: ReadStateAction
    operation_key: str
    body_digest: str
    membership_version: int
    membership_digest: str
    signature: bytes = field(repr=False)

    def signing_bytes(self) -> bytes:
        return canonical_json(
            {
                "domain": _DOMAIN,
                "cluster": self.cluster_id,
                "ingress": self.ingress_node,
                "audience": self.audience_node,
                "principal_kind": self.principal_kind,
                "principal_subject": self.principal_subject,
                "target": str(self.target_agent),
                "routed_generation": self.routed_generation,
                "action": str(self.action),
                "operation_key": self.operation_key,
                "body": self.body_digest,
                "membership_version": self.membership_version,
                "membership_digest": self.membership_digest,
            }
        )


@dataclass(frozen=True, slots=True)
class AuthorizedUserOrigin:
    request: UserOriginRequest
    body: bytes = field(repr=False)
    _verified: InitVar[object]

    def __post_init__(self, _verified: object) -> None:
        if _verified is not _VERIFIED:
            raise TypeError("AuthorizedUserOrigin must come from verify_user_origin")

    @property
    def principal(self) -> str:
        return f"{self.request.principal_kind}:{self.request.principal_subject}"


def user_origin_attempt_digest(request: UserOriginRequest) -> str:
    if len(request.signature) != ED25519_SIGNATURE_BYTES:
        raise InvalidSignatureError("an Ed25519 signature must be 64 bytes")
    return body_digest(request.signing_bytes() + request.signature)


def canonical_read_state_body(
    action: ReadStateAction, *, up_to_id: int | None = None, observed_revision: str | None = None
) -> bytes:
    action = _read_state_action(action)
    body: dict[str, object] = {"action": action.value}
    match (action, up_to_id, observed_revision):
        case (ReadStateAction.ADVANCE_SEEN, int() as cursor, None) if (
            type(cursor) is int and 0 < cursor <= MAX_SEQ
        ):
            body["up_to_id"] = cursor
        case (ReadStateAction.MARK, None, None):
            pass
        case (ReadStateAction.CLEAR, None, str() as revision):
            try:
                body["observed_revision"] = _CONFIRMED_REVISION.validate_python(revision)
            except ValidationError as exc:
                raise UserOriginScopeError("invalid confirmed read-state revision") from exc
        case _:
            raise UserOriginScopeError("invalid body for the read-state action")
    return canonical_json(body)


def _read_state_action(action: str) -> ReadStateAction:
    try:
        return ReadStateAction(action)
    except ValueError as exc:
        raise UserOriginScopeError("action is outside the user read-state grant") from exc


def verify_user_origin(
    trust: ClusterTrust,
    request: UserOriginRequest,
    *,
    local_node: str,
    target_agent: UUID,
    action: ReadStateAction,
    body: bytes,
) -> AuthorizedUserOrigin:
    if type(request) is not UserOriginRequest:
        raise UserOriginScopeError("request must carry a signed user origin")
    if request.cluster_id != trust.cluster_id:
        raise WrongClusterError("user origin belongs to another cluster")
    _check_scope(request, local_node=local_node, target_agent=target_agent, action=action)
    key = trust.require_user_read_state_ingress(request.ingress_node)
    if (request.membership_version, request.membership_digest) != (
        trust.revision.version,
        trust.revision.digest,
    ):
        raise StaleMembershipError("user origin does not use the committed membership revision")
    check_signature(trust.verify, key, request.signing_bytes(), request.signature)
    verified_body = bytes(body)
    if request.body_digest != body_digest(verified_body):
        raise InvalidSignatureError("body does not match the signed digest")
    _check_canonical_body(action, verified_body)
    return AuthorizedUserOrigin(request=request, body=verified_body, _verified=_VERIFIED)


def _check_scope(
    request: UserOriginRequest, *, local_node: str, target_agent: UUID, action: ReadStateAction
) -> None:
    if (
        request.audience_node != local_node
        or request.target_agent != target_agent
        or request.action != _read_state_action(action)
    ):
        raise UserOriginScopeError("user origin targets another node, agent or action")
    if (request.principal_kind, request.principal_subject) != ("cluster", "administrator"):
        raise UserOriginScopeError("user origin names an unsupported credential principal")
    if type(request.routed_generation) is not int or request.routed_generation < 0:
        raise UserOriginScopeError("user origin has an invalid target generation")
    if type(request.membership_version) is not int:
        raise UserOriginScopeError("user origin has an invalid membership version")
    try:
        _ = validate_idempotency_key(request.operation_key)
    except (TypeError, ValueError) as exc:
        raise UserOriginScopeError("user origin has an invalid operation key") from exc


def _check_canonical_body(action: ReadStateAction, body: bytes) -> None:
    try:
        raw = object_of(json.loads, body)
    except (UnicodeDecodeError, ValueError) as exc:
        raise UserOriginScopeError("read-state body must be canonical JSON") from exc
    match raw:
        case {"action": "advance_seen", "up_to_id": int() as cursor}:
            canonical = canonical_read_state_body(action, up_to_id=cursor)
        case {"action": "mark"}:
            canonical = canonical_read_state_body(action)
        case {"action": "clear", "observed_revision": str() as revision}:
            canonical = canonical_read_state_body(action, observed_revision=revision)
        case _:
            raise UserOriginScopeError("invalid body for the read-state action")
    if body != canonical:
        raise UserOriginScopeError("read-state body must be canonical and match the action")
