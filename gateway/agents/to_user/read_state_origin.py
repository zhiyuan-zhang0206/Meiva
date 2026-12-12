from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

from base.api_contracts.user_delivery import (
    AdvancePublicationSeen,
    ClearPublicationUnread,
    MarkPublicationUnread,
    PublicationReadCommand,
)
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest
from base.cluster.authority.peer_contract.user_origin import (
    ReadStateAction,
    UserOriginRequest,
    canonical_read_state_body,
)
from gateway.http.auth.request_principal import AuthPrincipal


def sign_publication_read_state(
    target: UUID,
    principal: AuthPrincipal,
    operation_key: str,
    command: PublicationReadCommand,
    *,
    trust: ClusterTrust,
    ingress_node: str,
    audience_node: str,
    routed_generation: int,
    signer: Callable[[bytes], bytes],
) -> tuple[UserOriginRequest, bytes]:
    _ = trust.require_user_read_state_ingress(ingress_node)
    _ = trust.require_active(audience_node)
    action = ReadStateAction(command.action)
    match command:
        case AdvancePublicationSeen(up_to_id=cursor):
            body = canonical_read_state_body(action, up_to_id=cursor)
        case ClearPublicationUnread(observed_revision=revision):
            body = canonical_read_state_body(action, observed_revision=revision)
        case MarkPublicationUnread():
            body = canonical_read_state_body(action)
    request = UserOriginRequest(
        cluster_id=trust.cluster_id,
        ingress_node=ingress_node,
        audience_node=audience_node,
        principal_kind=principal.kind,
        principal_subject=principal.subject,
        target_agent=target,
        routed_generation=routed_generation,
        action=action,
        operation_key=operation_key,
        body_digest=body_digest(body),
        membership_version=trust.revision.version,
        membership_digest=trust.revision.digest,
        signature=b"",
    )
    return replace(request, signature=signer(request.signing_bytes())), body
