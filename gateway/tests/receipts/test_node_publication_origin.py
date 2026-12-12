import pytest

from base.api_contracts.user_delivery import (
    AdvancePublicationSeen,
    ClearPublicationUnread,
    MarkPublicationUnread,
    PublicationReadCommand,
)
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    KEYS,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import UserIngressNotAuthorizedError
from base.cluster.authority.peer_contract.user_origin import ReadStateAction, verify_user_origin
from gateway.agents.to_user.read_state_origin import sign_publication_read_state
from gateway.http.auth.request_principal import AuthPrincipal

_PRINCIPAL = AuthPrincipal("cluster", "administrator")


@pytest.mark.parametrize(
    ("command", "canonical", "action"),
    [
        (
            AdvancePublicationSeen(action="advance_seen", up_to_id=41),
            b'{"action":"advance_seen","up_to_id":41}',
            ReadStateAction.ADVANCE_SEEN,
        ),
        (MarkPublicationUnread(action="mark"), b'{"action":"mark"}', ReadStateAction.MARK),
        (
            ClearPublicationUnread(action="clear", observed_revision="9007199254740993"),
            b'{"action":"clear","observed_revision":"9007199254740993"}',
            ReadStateAction.CLEAR,
        ),
    ],
)
def test_user_read_state_origin_keeps_identity_across_owner_changes(
    command: PublicationReadCommand, canonical: bytes, action: ReadStateAction
) -> None:
    trust = verify_document(signed_membership(user_read_state_ingress=frozenset({"laptop-air"})))
    for owner, generation in (("laptop-air", 0), ("air", 1)):
        request, body = sign_publication_read_state(
            AGENT,
            _PRINCIPAL,
            "read-once",
            command,
            trust=trust,
            ingress_node="laptop-air",
            audience_node=owner,
            routed_generation=generation,
            signer=KEYS["laptop-air"].sign,
        )
        proof = verify_user_origin(
            trust, request, local_node=owner, target_agent=AGENT, action=action, body=body
        )
        assert proof.principal == "cluster:administrator"
        assert proof.body == canonical
        assert proof.request.operation_key == "read-once"
        assert proof.request.routed_generation == generation


def test_ordinary_member_cannot_sign_a_read_state_command() -> None:
    trust = verify_document(signed_membership(user_read_state_ingress=frozenset({"laptop-air"})))

    def deny_signer(_message: bytes) -> bytes:
        pytest.fail("an ungranted ingress reached the node signer")

    with pytest.raises(UserIngressNotAuthorizedError):
        _ = sign_publication_read_state(
            AGENT,
            _PRINCIPAL,
            "read-once",
            MarkPublicationUnread(action="mark"),
            trust=trust,
            ingress_node="mini",
            audience_node="air",
            routed_generation=1,
            signer=deny_signer,
        )
