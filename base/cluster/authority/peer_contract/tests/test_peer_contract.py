from __future__ import annotations

import uuid
from dataclasses import replace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.cluster.authority.peer_contract.authority import (
    ActivatedAuthority,
    AuthorityStatus,
    StaleOriginError,
    UnprovenOriginError,
    activate_authority,
    authorize_agent_origin,
    freeze_authority,
    observe_supersession,
)
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.placement import (
    BrokenPlacementChainError,
    LinkKind,
    PlacementConflictError,
    PlacementLink,
    Reconciliation,
    StaleRedirectError,
    VerifiedPlacement,
    accept_redirect,
    reconcile_placement,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    AuthenticatedPeer,
    ClusterTrust,
    InvalidSignatureError,
    MembershipDocument,
    NodeKey,
    PeerContractError,
    PeerRequest,
    RevokedNodeError,
    StaleMembershipError,
    UnknownNodeError,
    WrongClusterError,
    authenticate_peer,
    body_digest,
    verify_membership,
)

CLUSTER = "preview-a"
AGENT = uuid.UUID("0190a000-0000-7000-8000-000000000001")


def _key(name: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(name.encode().ljust(32, b"\0"))


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


KEYS = {name: _key(name) for name in ("operator", "mini", "air", "mba", "evil")}


def _membership(
    *,
    cluster: str = CLUSTER,
    version: int = 1,
    revoked: frozenset[str] = frozenset(),
    signer: str = "operator",
) -> MembershipDocument:
    nodes = tuple(NodeKey(n, _public(KEYS[n])) for n in ("mini", "air", "mba"))
    unsigned = MembershipDocument(cluster, version, nodes, revoked, b"\0" * 64)
    return replace(unsigned, signature=KEYS[signer].sign(unsigned.signing_bytes()))


def _trust(*, revoked: frozenset[str] = frozenset(), signer: str = "operator") -> ClusterTrust:
    return verify_membership(
        cluster_id=CLUSTER,
        operator_key=_public(KEYS["operator"]),
        document=_membership(revoked=revoked, signer=signer),
        held_version=None,
        verify=verify_ed25519,
    )


def _link(
    *,
    index: int,
    owner: str,
    kind: LinkKind,
    previous: PlacementLink | None,
    signer: str,
    cluster: str = CLUSTER,
    agent: uuid.UUID = AGENT,
) -> PlacementLink:
    unsigned = PlacementLink(
        cluster,
        agent,
        index,
        owner,
        kind,
        None if previous is None else previous.digest(),
        signer,
        b"\0" * 64,
    )
    return replace(
        unsigned,
        signature=KEYS["operator" if signer == OPERATOR else signer].sign(unsigned.signing_bytes()),
    )


def _origin(owner: str = "mini") -> PlacementLink:
    return _link(index=0, owner=owner, kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR)


def _handoff(previous: PlacementLink, to: str, signer: str | None = None) -> PlacementLink:
    return _link(
        index=previous.generation + 1,
        owner=to,
        kind=LinkKind.HANDOFF,
        previous=previous,
        signer=signer or previous.owner_node,
    )


def _verified(*chain: PlacementLink) -> VerifiedPlacement:
    return verify_placement_chain(_trust(), AGENT, chain)


def test_signed_origin_and_handoff_chain_verifies() -> None:
    origin = _origin()
    handoff = _handoff(origin, "air")
    verified = _verified(origin, handoff)
    assert (verified.generation, verified.owner_node) == (1, "air")


def test_birth_is_attested_by_the_owning_runner() -> None:
    birth = _link(index=0, owner="air", kind=LinkKind.BIRTH, previous=None, signer="air")
    assert _verified(birth).owner_node == "air"
    forged = _link(index=0, owner="air", kind=LinkKind.BIRTH, previous=None, signer="mini")
    with pytest.raises(BrokenPlacementChainError):
        _ = _verified(forged)


def test_tampered_or_foreign_signature_is_rejected() -> None:
    origin = _origin()
    with pytest.raises(InvalidSignatureError):
        _ = _verified(replace(origin, owner_node="air"))
    with pytest.raises(InvalidSignatureError):
        _ = _verified(origin, replace(_handoff(origin, "air"), signature=b"\1" * 64))
    with pytest.raises(InvalidSignatureError):
        _ = _verified(replace(origin, signature=KEYS["evil"].sign(origin.signing_bytes())))


def test_handoff_must_come_from_the_previous_owner() -> None:
    origin = _origin("mini")
    with pytest.raises(BrokenPlacementChainError):
        _ = _verified(origin, _handoff(origin, "air", signer="mba"))


def test_wrong_cluster_is_rejected_for_links_and_membership() -> None:
    foreign = _link(
        index=0, owner="mini", kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR, cluster="other"
    )
    with pytest.raises(WrongClusterError):
        _ = _verified(foreign)
    with pytest.raises(WrongClusterError):
        _ = verify_membership(
            cluster_id=CLUSTER,
            operator_key=_public(KEYS["operator"]),
            document=_membership(cluster="other"),
            held_version=None,
            verify=verify_ed25519,
        )


def test_chain_for_another_agent_or_with_a_gap_is_rejected() -> None:
    origin = _origin()
    with pytest.raises(BrokenPlacementChainError):
        _ = verify_placement_chain(_trust(), uuid.UUID(int=7), (origin,))
    gap = _link(index=2, owner="air", kind=LinkKind.HANDOFF, previous=origin, signer="mini")
    with pytest.raises(BrokenPlacementChainError):
        _ = _verified(origin, gap)
    with pytest.raises(BrokenPlacementChainError):
        _ = _verified()


def test_membership_signed_by_a_non_operator_or_rolled_back_is_rejected() -> None:
    with pytest.raises(InvalidSignatureError):
        _ = _trust(signer="evil")
    with pytest.raises(StaleMembershipError):
        _ = verify_membership(
            cluster_id=CLUSTER,
            operator_key=_public(KEYS["operator"]),
            document=_membership(version=1),
            held_version=2,
            verify=verify_ed25519,
        )


def test_revoked_or_unknown_head_owner_cannot_hold_a_chain() -> None:
    origin = _origin("air")
    with pytest.raises(RevokedNodeError):
        _ = verify_placement_chain(_trust(revoked=frozenset({"air"})), AGENT, (origin,))
    with pytest.raises(UnknownNodeError):
        _ = verify_placement_chain(_trust(), AGENT, (_origin("ghost"),))


def test_verified_evidence_cannot_be_constructed_directly() -> None:
    with pytest.raises(TypeError):
        _ = VerifiedPlacement(CLUSTER, AGENT, "air", ("x",), object())
    with pytest.raises(TypeError):
        _ = AuthenticatedPeer(CLUSTER, "air", object())


def test_two_claims_at_one_generation_are_a_conflict_in_every_direction() -> None:
    origin = _origin()
    to_air = _verified(origin, _handoff(origin, "air"))
    to_mba = _verified(origin, _handoff(origin, "mba"))
    assert reconcile_placement(to_air, to_mba) is Reconciliation.CONFLICT
    assert reconcile_placement(to_mba, to_air) is Reconciliation.CONFLICT


def test_extension_prefix_and_equal_chains_reconcile() -> None:
    origin = _origin()
    handoff = _handoff(origin, "air")
    short, long = _verified(origin), _verified(origin, handoff)
    assert reconcile_placement(short, long) is Reconciliation.NEWER
    assert reconcile_placement(long, short) is Reconciliation.STALE
    assert reconcile_placement(long, _verified(origin, handoff)) is Reconciliation.SAME


def test_forked_history_with_a_higher_head_is_a_conflict_not_newer() -> None:
    origin = _origin()
    held = _verified(origin, _handoff(origin, "air"))
    fork_first = _handoff(origin, "mba")
    forked = _verified(origin, fork_first, _handoff(fork_first, "mini"))
    assert reconcile_placement(held, forked) is Reconciliation.CONFLICT


def _active(verified: VerifiedPlacement) -> ActivatedAuthority:
    return activate_authority(local_node=verified.owner_node, current=None, verified=verified)


def test_activation_requires_this_node_to_be_the_head_owner() -> None:
    origin = _origin("mini")
    with pytest.raises(PeerContractError):
        _ = activate_authority(local_node="air", current=None, verified=_verified(origin))


def test_activation_is_idempotent_for_a_lost_reply_but_never_unfreezes() -> None:
    origin = _origin("mini")
    verified = _verified(origin)
    active = _active(verified)
    assert activate_authority(local_node="mini", current=active, verified=verified) == active
    frozen = freeze_authority(active)
    with pytest.raises(PeerContractError):
        _ = activate_authority(local_node="mini", current=frozen, verified=verified)


def test_target_activates_only_a_strictly_newer_chain() -> None:
    origin = _origin("mini")
    handoff = _handoff(origin, "air")
    old = _active(_verified(origin))
    activated = activate_authority(
        local_node="air", current=None, verified=_verified(origin, handoff)
    )
    assert activated.writable and activated.generation == 1
    with pytest.raises(PeerContractError):
        _ = activate_authority(local_node="mini", current=activated, verified=_verified(origin))
    assert old.generation == 0


def test_verified_grant_to_another_node_relinquishes_the_old_owner() -> None:
    origin = _origin("mini")
    handoff = _handoff(origin, "air")
    old = _active(_verified(origin))
    after = observe_supersession(
        local_node="mini", current=old, verified=_verified(origin, handoff)
    )
    assert after.status is AuthorityStatus.RELINQUISHED and not after.writable
    assert (after.generation, after.owner_node) == (1, "air")


def test_supersession_ignores_stale_same_and_own_chains() -> None:
    origin = _origin("mini")
    handoff = _handoff(origin, "air")
    current = _active(_verified(origin))
    assert (
        observe_supersession(local_node="mini", current=current, verified=_verified(origin))
        == current
    )
    air_active = _active(_verified(origin, handoff))
    assert (
        observe_supersession(local_node="air", current=air_active, verified=_verified(origin))
        == air_active
    )


def test_conflicting_claim_raises_and_freeze_stops_writes() -> None:
    origin = _origin("mini")
    current = activate_authority(
        local_node="air", current=None, verified=_verified(origin, _handoff(origin, "air"))
    )
    rival = _verified(origin, _handoff(origin, "mba"))
    with pytest.raises(PlacementConflictError):
        _ = observe_supersession(local_node="air", current=current, verified=rival)
    with pytest.raises(PlacementConflictError):
        _ = activate_authority(local_node="mba", current=current, verified=rival)
    assert not freeze_authority(current).writable
    relinquished = replace(current, status=AuthorityStatus.RELINQUISHED)
    assert freeze_authority(relinquished) == relinquished


def test_redirect_must_be_signed_and_strictly_higher_than_the_route() -> None:
    origin = _origin("mini")
    handoff = _handoff(origin, "air")
    assert accept_redirect(_trust(), AGENT, 0, (origin, handoff)).owner_node == "air"
    assert accept_redirect(_trust(), AGENT, 0, (origin, handoff)) == accept_redirect(
        _trust(), AGENT, 0, (origin, handoff)
    )
    with pytest.raises(StaleRedirectError):
        _ = accept_redirect(_trust(), AGENT, 1, (origin, handoff))
    with pytest.raises(InvalidSignatureError):
        _ = accept_redirect(_trust(), AGENT, 0, (origin, replace(handoff, owner_node="mba")))


def _request(
    *, sender: str = "mba", audience: str = "mini", body: bytes = b"{}", cluster: str = CLUSTER
) -> PeerRequest:
    unsigned = PeerRequest(cluster, sender, audience, body_digest(body), b"\0" * 64)
    return replace(unsigned, signature=KEYS[sender].sign(unsigned.signing_bytes()))


def test_peer_authentication_binds_cluster_audience_body_and_key() -> None:
    peer = authenticate_peer(_trust(), _request(), audience_node="mini", body=b"{}")
    assert (peer.cluster_id, peer.node_id) == (CLUSTER, "mba")
    with pytest.raises(PeerContractError):
        _ = authenticate_peer(_trust(), _request(), audience_node="air", body=b"{}")
    with pytest.raises(InvalidSignatureError):
        _ = authenticate_peer(_trust(), _request(), audience_node="mini", body=b"{ }")
    with pytest.raises(WrongClusterError):
        _ = authenticate_peer(_trust(), _request(cluster="other"), audience_node="mini", body=b"{}")
    forged = replace(_request(), signature=KEYS["evil"].sign(_request().signing_bytes()))
    with pytest.raises(InvalidSignatureError):
        _ = authenticate_peer(_trust(), forged, audience_node="mini", body=b"{}")


def test_revoked_or_unenrolled_sender_is_not_authenticated() -> None:
    with pytest.raises(RevokedNodeError):
        _ = authenticate_peer(
            _trust(revoked=frozenset({"mba"})), _request(), audience_node="mini", body=b"{}"
        )
    with pytest.raises(UnknownNodeError):
        _ = authenticate_peer(
            _trust(), replace(_request(), sender_node="evil"), audience_node="mini", body=b"{}"
        )


def test_authenticated_peer_is_not_an_owner_and_agent_origin_needs_the_verified_owner() -> None:
    origin = _origin("mba")
    known = _verified(origin)
    peer = authenticate_peer(_trust(), _request(sender="mba"), audience_node="mini", body=b"{}")
    proof = authorize_agent_origin(peer, claimed_generation=0, known=known)
    assert (proof.principal, proof.generation) == (f"agent:{AGENT}", 0)
    other = authenticate_peer(_trust(), _request(sender="air"), audience_node="mini", body=b"{}")
    with pytest.raises(PeerContractError):
        _ = authorize_agent_origin(other, claimed_generation=0, known=known)


def test_agent_origin_below_or_above_the_verified_generation_is_rejected() -> None:
    origin = _origin("mini")
    known = _verified(origin, _handoff(origin, "mba"))
    peer = authenticate_peer(_trust(), _request(sender="mba"), audience_node="mini", body=b"{}")
    with pytest.raises(StaleOriginError):
        _ = authorize_agent_origin(peer, claimed_generation=0, known=known)
    with pytest.raises(UnprovenOriginError):
        _ = authorize_agent_origin(peer, claimed_generation=5, known=known)


def test_the_verifier_is_the_only_trust_source_and_the_adapter_rejects_malformed_input() -> None:
    document = _membership()
    with pytest.raises(InvalidSignatureError):
        _ = verify_membership(
            cluster_id=CLUSTER,
            operator_key=_public(KEYS["operator"]),
            document=document,
            held_version=None,
            verify=lambda _key, _message, _signature: False,
        )
    message = b"m"
    signature = KEYS["mini"].sign(message)
    assert verify_ed25519(_public(KEYS["mini"]), message, signature)
    assert not verify_ed25519(_public(KEYS["mini"]), message, signature[:-1])
    assert not verify_ed25519(b"short", message, signature)
    assert not verify_ed25519(_public(KEYS["air"]), message, signature)
