from dataclasses import replace

import pytest

from base.cluster.authority.peer_contract.publication_read_ack import (
    PublicationReadAck,
    PublicationReadAckScopeError,
    PublicationReadAttempt,
    VerifiedPublicationReadAck,
    sign_publication_read_ack,
    verify_publication_read_ack,
)
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    KEYS,
    OTHER_AGENT,
    signed_membership,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    InvalidSignatureError,
    RevokedNodeError,
    WrongClusterError,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    ReadStateAction,
    UserOriginRequest,
    canonical_read_state_body,
    user_origin_attempt_digest,
    verify_user_origin,
)
from base.cluster.authority.peer_contract.wire import (
    PeerWireError,
    decode_publication_read_ack,
    decode_user_origin_request,
)

_RESULT = b'{"seen_up_to":12,"revision":"17"}'
_INGRESS = "laptop-air"


def _trust() -> ClusterTrust:
    return verify_document(signed_membership(user_read_state_ingress=frozenset({_INGRESS})))


def _request(trust: ClusterTrust) -> UserOriginRequest:
    unsigned = UserOriginRequest(
        CLUSTER,
        _INGRESS,
        "mini",
        "cluster",
        "administrator",
        AGENT,
        0,
        ReadStateAction.MARK,
        "read-state-once",
        body_digest(canonical_read_state_body(ReadStateAction.MARK)),
        trust.revision.version,
        trust.revision.digest,
        b"",
    )
    return _sign_request(unsigned)


def _sign_request(request: UserOriginRequest) -> UserOriginRequest:
    return replace(request, signature=KEYS[_INGRESS].sign(request.signing_bytes()))


def _ack(trust: ClusterTrust, request: UserOriginRequest) -> PublicationReadAck:
    proof = verify_user_origin(
        trust,
        request,
        local_node=request.audience_node,
        target_agent=request.target_agent,
        action=request.action,
        body=canonical_read_state_body(request.action),
    )
    return sign_publication_read_ack(proof, _RESULT, sign=KEYS[request.audience_node].sign)


def _verify(
    trust: ClusterTrust,
    ack: PublicationReadAck,
    request: UserOriginRequest,
    result: bytes = _RESULT,
) -> VerifiedPublicationReadAck:
    return verify_publication_read_ack(
        trust,
        ack,
        expected=PublicationReadAttempt(
            ingress_node=request.ingress_node,
            owner_node=request.audience_node,
            target_agent=request.target_agent,
            generation=request.routed_generation,
            request_digest=user_origin_attempt_digest(request),
        ),
        result=result,
    )


def test_read_ack_verifies_exact_result_bytes_and_attempt() -> None:
    trust = _trust()
    request = _request(trust)
    original = _ack(trust, request)
    decoded = decode_publication_read_ack(original.signing_bytes(), original.signature)
    verified = _verify(trust, decoded, request)
    assert verified.ack == original and verified.result == _RESULT
    assert original.request_digest == body_digest(request.signing_bytes() + request.signature)
    with pytest.raises(InvalidSignatureError, match="result"):
        _ = _verify(trust, decoded, request, _RESULT + b" ")
    with pytest.raises(PeerWireError):
        _ = decode_user_origin_request(original.signing_bytes(), original.signature)


def test_signed_reply_from_a_previous_attempt_cannot_settle_a_redirect() -> None:
    trust = _trust()
    initial = _request(trust)
    redirected = _sign_request(replace(initial, audience_node="air", routed_generation=1))
    old_ack = _ack(trust, initial)
    assert old_ack.request_digest != user_origin_attempt_digest(redirected)
    with pytest.raises(PublicationReadAckScopeError, match="another attempt"):
        _ = _verify(trust, old_ack, redirected)
    assert _verify(trust, _ack(trust, redirected), redirected).result == _RESULT


@pytest.mark.parametrize(
    "changed_request",
    [
        {"operation_key": "another-operation"},
        {"principal_subject": "another-principal"},
        {"target_agent": OTHER_AGENT},
        {"action": ReadStateAction.CLEAR},
        {"body_digest": body_digest(b"another-body")},
        {"signature": b"\0" * 64},
    ],
)
def test_read_ack_rejects_other_signed_request_bytes(changed_request: dict[str, object]) -> None:
    trust = _trust()
    request = _request(trust)
    ack = _ack(trust, request)
    with pytest.raises(PublicationReadAckScopeError, match="another attempt"):
        _ = _verify(trust, ack, replace(request, **changed_request))


def test_read_ack_requires_the_current_active_owner_key() -> None:
    trust = _trust()
    request = _request(trust)
    ack = _ack(trust, request)
    impostor = replace(ack, signature=KEYS["air"].sign(ack.signing_bytes()))
    with pytest.raises(InvalidSignatureError):
        _ = _verify(trust, impostor, request)
    with pytest.raises(WrongClusterError):
        _ = _verify(trust, replace(ack, cluster_id="other"), request)
    revoked = verify_document(
        signed_membership(version=2, previous=trust.revision, revoked=frozenset({"mini"})),
        held=trust.revision,
    )
    with pytest.raises(RevokedNodeError):
        _ = _verify(revoked, ack, request)


@pytest.mark.parametrize(
    "change",
    [
        (b'"owner":"mini"', b'"owner": "mini"'),
        (b'"owner":"mini"', b'"owner":"mini","owner":"mini"'),
        (b'"generation":0', b'"generation":true'),
        (b'"generation":0', b'"generation":9223372036854775808'),
        (b'"meiva.publication-read-ack.v1"', b'"meiva.publication-read-ack.v2"'),
    ],
)
def test_read_ack_codec_rejects_noncanonical_payloads(change: tuple[bytes, bytes]) -> None:
    trust = _trust()
    ack = _ack(trust, _request(trust))
    original = ack.signing_bytes()
    malformed = original.replace(*change, 1)
    assert malformed != original
    with pytest.raises(PeerWireError):
        _ = decode_publication_read_ack(malformed, ack.signature)
