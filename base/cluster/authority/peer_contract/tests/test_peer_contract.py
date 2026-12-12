from __future__ import annotations

import uuid
from dataclasses import asdict, replace

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.cluster.authority.peer_contract.authority import (
    AuthorityState,
    AuthorityStatus,
    AuthorityUpdate,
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
    PlacementPrefix,
    Reconciliation,
    StaleRedirectError,
    accept_redirect,
    reconcile_placement,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    AuthenticatedPeer,
    ClusterTrust,
    InvalidSignatureError,
    MembershipConflictError,
    MembershipDocument,
    MembershipGapError,
    MembershipRevision,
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
OTHER_AGENT = uuid.UUID("0190a000-0000-7000-8000-000000000002")
EMPTY = PlacementPrefix(CLUSTER, AGENT)
ABSENT = AuthorityState(EMPTY)


def _key(name: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(name.encode().ljust(32, b"\0"))


def _public(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


KEYS = {name: _key(name) for name in ("operator", "mini", "air", "mba", "evil")}


def _membership(
    *,
    cluster: str = CLUSTER,
    version: int = 1,
    previous: MembershipRevision | None = None,
    revoked: frozenset[str] = frozenset(),
    signer: str = "operator",
    nodes: tuple[NodeKey, ...] | None = None,
) -> MembershipDocument:
    if nodes is None:
        nodes = tuple(NodeKey(n, _public(KEYS[n])) for n in ("mini", "air", "mba"))
    previous_digest = None if previous is None else previous.digest
    unsigned = MembershipDocument(cluster, version, previous_digest, nodes, revoked, b"")
    return replace(unsigned, signature=KEYS[signer].sign(unsigned.signing_bytes()))


def _verify_membership(
    document: MembershipDocument, *, held: MembershipRevision | None = None
) -> ClusterTrust:
    return verify_membership(
        cluster_id=CLUSTER,
        operator_key=_public(KEYS["operator"]),
        document=document,
        held=held,
        verify=verify_ed25519,
    )


def _trust(*, revoked: frozenset[str] = frozenset()) -> ClusterTrust:
    return _verify_membership(_membership(revoked=revoked))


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


def _verified(*chain: PlacementLink) -> PlacementPrefix:
    return verify_placement_chain(_trust(), held=EMPTY, chain=chain)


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
        _ = _verify_membership(_membership(cluster="other"))


def test_chain_for_another_agent_or_with_a_gap_is_rejected() -> None:
    origin = _origin()
    with pytest.raises(BrokenPlacementChainError):
        _ = verify_placement_chain(
            _trust(), held=PlacementPrefix(CLUSTER, OTHER_AGENT), chain=(origin,)
        )
    gap = _link(index=2, owner="air", kind=LinkKind.HANDOFF, previous=origin, signer="mini")
    with pytest.raises(BrokenPlacementChainError):
        _ = _verified(origin, gap)
    with pytest.raises(BrokenPlacementChainError):
        _ = _verified()


def test_membership_signed_by_a_non_operator_or_rolled_back_is_rejected() -> None:
    with pytest.raises(InvalidSignatureError):
        _ = _verify_membership(_membership(signer="evil"))
    genesis = _trust().revision
    held = _verify_membership(_membership(version=2, previous=genesis), held=genesis).revision
    with pytest.raises(StaleMembershipError):
        _ = _verify_membership(_membership(version=1), held=held)


def test_offline_runner_must_replay_the_intervening_revocation() -> None:
    original = _verify_membership(_membership())
    second = _membership(version=2, previous=original.revision, revoked=frozenset({"air"}))
    revoked = _verify_membership(second, held=original.revision)
    reused_key = _membership(version=3, previous=revoked.revision)
    with pytest.raises(MembershipGapError, match="expected membership v2"):
        _ = _verify_membership(reused_key, held=original.revision)
    with pytest.raises(RevokedNodeError, match="retired public key"):
        _ = _verify_membership(reused_key, held=revoked.revision)

    rotated_keys = tuple(
        NodeKey("air", _public(KEYS["evil"])) if node.node_id == "air" else node
        for node in second.nodes
    )
    rotated = _membership(version=3, previous=revoked.revision, nodes=rotated_keys)
    restored = _verify_membership(rotated, held=revoked.revision)
    assert restored.revision.version == 3
    assert restored.require_active("air") == _public(KEYS["evil"])
    assert NodeKey("air", _public(KEYS["air"])) in restored.revision.retired_keys


def test_membership_bootstrap_requires_the_initial_signed_revision() -> None:
    genesis = _trust()
    future = _membership(version=2, previous=genesis.revision)
    with pytest.raises(MembershipGapError, match="expected membership v1"):
        _ = _verify_membership(future)
    with pytest.raises(MembershipConflictError, match="does not extend"):
        _ = _verify_membership(_membership(previous=genesis.revision))


def test_membership_successor_is_bound_to_one_predecessor() -> None:
    genesis = _trust().revision
    left = _verify_membership(_membership(version=2, previous=genesis), held=genesis).revision
    right = _verify_membership(
        _membership(version=2, previous=genesis, revoked=frozenset({"mba"})), held=genesis
    ).revision
    successor = _membership(version=3, previous=left)
    assert _verify_membership(successor, held=left).revision.version == 3
    with pytest.raises(MembershipConflictError, match="does not extend"):
        _ = _verify_membership(successor, held=right)
    with pytest.raises(InvalidSignatureError):
        _ = _verify_membership(replace(successor, previous_digest=right.digest), held=right)


def test_same_membership_version_requires_the_same_canonical_digest() -> None:
    original = _membership()
    held = _verify_membership(original).revision
    reordered = replace(original, nodes=original.nodes[::-1])
    assert _verify_membership(reordered, held=held).revision == held
    with pytest.raises(MembershipConflictError):
        _ = _verify_membership(_membership(revoked=frozenset({"air"})), held=held)
    newer = _verify_membership(
        _membership(version=2, previous=held, revoked=frozenset({"air"})), held=held
    )
    assert newer.revision.version == 2
    assert newer.revision.digest != held.digest
    with pytest.raises(RevokedNodeError):
        _ = newer.require_active("air")


def test_duplicate_member_keys_cannot_change_meaning_when_reordered() -> None:
    document = _membership()
    duplicate = replace(document, nodes=(*document.nodes, NodeKey("mini", _public(KEYS["evil"]))))
    signed = replace(duplicate, signature=KEYS["operator"].sign(duplicate.signing_bytes()))
    with pytest.raises(PeerContractError, match="repeats a node id"):
        _ = _verify_membership(signed)


@pytest.mark.parametrize("revoke_original", [False, True])
def test_a_public_key_cannot_authenticate_two_nodes(revoke_original: bool) -> None:
    revoked: frozenset[str] = frozenset({"air"}) if revoke_original else frozenset()
    nodes = (*_membership().nodes, NodeKey("air-alias", _public(KEYS["air"])))
    with pytest.raises(PeerContractError, match="shares a public key"):
        _ = _verify_membership(_membership(nodes=nodes, revoked=revoked))


@pytest.mark.parametrize("node_id", ["air", "air-alias"])
def test_retired_key_cannot_reenroll_after_its_record_leaves_the_roster(node_id: str) -> None:
    original = _verify_membership(_membership())
    revoked = _verify_membership(
        _membership(version=2, previous=original.revision, revoked=frozenset({"air"})),
        held=original.revision,
    )
    remaining = tuple(node for node in original.revision.keys if node.node_id != "air")
    pruned = _verify_membership(
        _membership(version=3, previous=revoked.revision, nodes=remaining), held=revoked.revision
    )
    retired = NodeKey("air", _public(KEYS["air"]))
    assert pruned.revision.retired_keys == frozenset({retired})

    attempted = _membership(
        version=4,
        previous=pruned.revision,
        nodes=(*remaining, NodeKey(node_id, retired.public_key)),
    )
    with pytest.raises(RevokedNodeError, match="retired public key"):
        _ = _verify_membership(attempted, held=pruned.revision)
    if node_id != retired.node_id:
        with pytest.raises(PeerContractError, match="changes the node id"):
            _ = _verify_membership(
                _membership(
                    version=4,
                    previous=pruned.revision,
                    nodes=attempted.nodes,
                    revoked=frozenset({node_id}),
                ),
                held=pruned.revision,
            )

    replacement = NodeKey(node_id, _public(KEYS["evil"]))
    reenrolled = _verify_membership(
        _membership(version=4, previous=pruned.revision, nodes=(*remaining, replacement)),
        held=pruned.revision,
    )
    historical = _link(index=0, owner="air", kind=LinkKind.BIRTH, previous=None, signer="air")
    assert (
        verify_placement_chain(
            reenrolled, held=_verified(historical), chain=(historical,)
        ).owner_node
        == "air"
    )

    unsigned = replace(_request(sender="air"), sender_node=node_id)
    signed = replace(unsigned, signature=KEYS["evil"].sign(unsigned.signing_bytes()))
    assert _peer(signed, trust=reenrolled).node_id == node_id
    legacy = replace(unsigned, signature=KEYS["air"].sign(unsigned.signing_bytes()))
    with pytest.raises(InvalidSignatureError):
        _ = _peer(legacy, trust=reenrolled)


def test_reassignment_cannot_skip_the_key_retirement_boundary() -> None:
    held = _trust().revision
    renamed = tuple(
        replace(node, node_id="air-alias") if node.node_id == "air" else node for node in held.keys
    )
    with pytest.raises(RevokedNodeError, match="retired public key"):
        _ = _verify_membership(_membership(version=2, previous=held, nodes=renamed), held=held)


def test_revoked_or_unknown_head_owner_cannot_be_first_accepted() -> None:
    origin = _origin("air")
    with pytest.raises(RevokedNodeError):
        _ = verify_placement_chain(_trust(revoked=frozenset({"air"})), held=EMPTY, chain=(origin,))
    with pytest.raises(UnknownNodeError):
        _ = _verified(_origin("ghost"))


def test_revoked_signature_is_grandfathered_only_in_the_durable_prefix() -> None:
    origin = _origin("mini")
    handoff = _handoff(origin, "air")
    onward = _handoff(handoff, "mba")
    chain = (origin, handoff, onward)
    held_membership = _trust().revision
    revoked = _verify_membership(
        _membership(version=2, previous=held_membership, revoked=frozenset({"mini"})),
        held=held_membership,
    )
    with pytest.raises(RevokedNodeError):
        _ = verify_placement_chain(revoked, held=_verified(origin), chain=chain)

    held = _verified(origin, handoff)
    assert verify_placement_chain(revoked, held=held, chain=chain).owner_node == "mba"
    assert verify_placement_chain(revoked, held=held, chain=chain[:2]) == held
    with pytest.raises(RevokedNodeError):
        _ = verify_placement_chain(revoked, held=held, chain=(origin, _handoff(origin, "mba")))


def test_accepted_revoked_head_can_be_loaded_and_recovered_by_operator() -> None:
    origin = _origin("mini")
    held = _verified(origin)
    trust = _trust(revoked=frozenset({"mini"}))
    assert verify_placement_chain(trust, held=held, chain=(origin,)) == held
    with pytest.raises(RevokedNodeError):
        _ = activate_authority(
            trust,
            local_node="mini",
            current=AuthorityState(held, AuthorityStatus.ACTIVE),
            chain=(origin,),
        )
    recovery = _link(index=1, owner="mba", kind=LinkKind.RECOVERY, previous=origin, signer=OPERATOR)
    assert verify_placement_chain(trust, held=held, chain=(origin, recovery)).owner_node == "mba"


def test_extension_prefix_and_equal_chains_reconcile() -> None:
    origin = _origin()
    handoff = _handoff(origin, "air")
    short, long = _verified(origin), _verified(origin, handoff)
    assert reconcile_placement(short, long) is Reconciliation.NEWER
    assert reconcile_placement(long, short) is Reconciliation.STALE
    assert reconcile_placement(long, _verified(origin, handoff)) is Reconciliation.SAME


def _read_committed(update: AuthorityUpdate | None) -> AuthorityState:
    assert update is not None
    return AuthorityState(update.placement, update.status)


def _active(*chain: PlacementLink) -> AuthorityState:
    return _read_committed(
        activate_authority(_trust(), local_node=chain[-1].owner_node, current=ABSENT, chain=chain)
    )


@pytest.mark.parametrize("depth", [1, 2])
def test_all_placement_transitions_reject_a_signed_fork(depth: int) -> None:
    origin = _origin()
    air = _handoff(origin, "air")
    current = _active(origin, air)
    mba = _handoff(origin, "mba")
    fork = (origin, mba) if depth == 1 else (origin, mba, _handoff(mba, "mini"))
    assert reconcile_placement(current.placement, _verified(*fork)) is Reconciliation.CONFLICT
    assert reconcile_placement(_verified(*fork), current.placement) is Reconciliation.CONFLICT
    with pytest.raises(PlacementConflictError):
        _ = activate_authority(
            _trust(), local_node=fork[-1].owner_node, current=current, chain=fork
        )
    with pytest.raises(PlacementConflictError):
        _ = observe_supersession(_trust(), current=current, chain=fork)
    with pytest.raises(PlacementConflictError):
        _ = accept_redirect(_trust(), held=current.placement, routed_generation=0, chain=fork)
    assert not _read_committed(freeze_authority(current)).writable


@pytest.mark.parametrize(
    ("cluster", "agent", "error"),
    [("other", AGENT, WrongClusterError), (CLUSTER, OTHER_AGENT, BrokenPlacementChainError)],
)
def test_placement_transitions_reject_wrong_scope_even_at_bootstrap(
    cluster: str, agent: uuid.UUID, error: type[PeerContractError]
) -> None:
    link = _link(
        index=0,
        owner="mini",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        cluster=cluster,
        agent=agent,
    )
    with pytest.raises(error):
        _ = activate_authority(_trust(), local_node="mini", current=ABSENT, chain=(link,))
    with pytest.raises(error):
        _ = observe_supersession(_trust(), current=ABSENT, chain=(link,))
    with pytest.raises(error):
        _ = accept_redirect(_trust(), held=EMPTY, routed_generation=-1, chain=(link,))


def test_activation_requires_the_head_owner_and_cannot_unfreeze() -> None:
    origin = _origin("mini")
    with pytest.raises(PeerContractError, match="head owner"):
        _ = activate_authority(_trust(), local_node="air", current=ABSENT, chain=(origin,))
    current = _active(origin)
    assert activate_authority(_trust(), local_node="mini", current=current, chain=(origin,)) is None
    frozen = _read_committed(freeze_authority(current))
    with pytest.raises(PeerContractError, match="frozen"):
        _ = activate_authority(_trust(), local_node="mini", current=frozen, chain=(origin,))


def test_observing_a_handoff_relinquishes_the_old_generation() -> None:
    origin = _origin()
    handoff = _handoff(origin, "air")
    current = _active(origin)
    after = _read_committed(
        observe_supersession(_trust(), current=current, chain=(origin, handoff))
    )
    assert after.status is AuthorityStatus.RELINQUISHED and not after.writable
    assert (after.placement.generation, after.placement.owner_node) == (1, "air")
    assert observe_supersession(_trust(), current=after, chain=(origin,)) is None
    assert observe_supersession(_trust(), current=after, chain=(origin, handoff)) is None


def test_handoff_back_to_local_requires_committing_the_new_activation() -> None:
    origin = _origin()
    outbound = _handoff(origin, "air")
    chain = (origin, outbound, _handoff(outbound, "mini"))
    current = _read_committed(observe_supersession(_trust(), current=_active(origin), chain=chain))
    assert (current.placement.generation, current.placement.owner_node) == (2, "mini")
    assert current.status is AuthorityStatus.RELINQUISHED
    with pytest.raises(PeerContractError, match="stale"):
        _ = activate_authority(_trust(), local_node="mini", current=current, chain=(origin,))

    candidate = activate_authority(_trust(), local_node="mini", current=current, chain=chain)
    assert candidate is not None and not hasattr(candidate, "writable")
    assert not current.writable
    committed = _read_committed(candidate)
    assert committed.writable and committed.placement.generation == 2
    assert activate_authority(_trust(), local_node="mini", current=committed, chain=chain) is None


def test_redirect_must_be_signed_and_advance_both_the_route_and_durable_prefix() -> None:
    origin = _origin()
    handoff = _handoff(origin, "air")
    chain = (origin, handoff)
    held = _verified(origin)
    accepted = accept_redirect(_trust(), held=held, routed_generation=0, chain=chain)
    assert accepted.owner_node == "air"
    assert accept_redirect(_trust(), held=accepted, routed_generation=0, chain=chain) == accepted
    with pytest.raises(StaleRedirectError):
        _ = accept_redirect(_trust(), held=held, routed_generation=1, chain=chain)
    with pytest.raises(StaleRedirectError):
        _ = accept_redirect(_trust(), held=accepted, routed_generation=-1, chain=(origin,))
    with pytest.raises(InvalidSignatureError):
        _ = accept_redirect(
            _trust(),
            held=held,
            routed_generation=0,
            chain=(origin, replace(handoff, owner_node="mba")),
        )


def _request(
    *,
    sender: str = "mba",
    audience: str = "mini",
    body: bytes = b"{}",
    cluster: str = CLUSTER,
    agent: uuid.UUID = AGENT,
    generation: int = 0,
    action: str = "inbox.accept",
) -> PeerRequest:
    unsigned = PeerRequest(
        cluster, sender, audience, agent, generation, action, body_digest(body), b""
    )
    return replace(unsigned, signature=KEYS[sender].sign(unsigned.signing_bytes()))


def _peer(request: PeerRequest, *, trust: ClusterTrust | None = None) -> AuthenticatedPeer:
    return authenticate_peer(
        trust if trust is not None else _trust(),
        request,
        audience_node="mini",
        action="inbox.accept",
        body=b"{}",
    )


def test_peer_authentication_returns_all_signed_scope() -> None:
    peer = _peer(_request(generation=2))
    assert peer.cluster_id == CLUSTER
    assert peer.node_id == "mba"
    assert peer.audience_node == "mini"
    assert peer.agent == AGENT
    assert peer.generation == 2
    assert peer.action == "inbox.accept"
    assert peer.body_digest == body_digest(b"{}")


def test_peer_authentication_rejects_wrong_destination_body_cluster_and_key() -> None:
    with pytest.raises(PeerContractError, match="addressed"):
        _ = _peer(_request(audience="air"))
    with pytest.raises(PeerContractError, match="addressed"):
        _ = _peer(_request(action="inbox.lookup"))
    with pytest.raises(InvalidSignatureError, match="body"):
        _ = _peer(_request(body=b"{ }"))
    with pytest.raises(WrongClusterError):
        _ = _peer(_request(cluster="other"))
    forged = replace(_request(), signature=KEYS["evil"].sign(_request().signing_bytes()))
    with pytest.raises(InvalidSignatureError):
        _ = _peer(forged)


@pytest.mark.parametrize(
    "tampered",
    [
        replace(_request(), agent=OTHER_AGENT),
        replace(_request(), generation=5),
        replace(_request(action="inbox.lookup"), action="inbox.accept"),
        replace(_request(audience="air"), audience_node="mini"),
    ],
)
def test_changing_any_signed_origin_scope_breaks_authentication(tampered: PeerRequest) -> None:
    with pytest.raises(InvalidSignatureError):
        _ = _peer(tampered)


def test_revoked_or_unenrolled_sender_is_not_authenticated() -> None:
    with pytest.raises(RevokedNodeError):
        _ = _peer(_request(), trust=_trust(revoked=frozenset({"mba"})))
    with pytest.raises(UnknownNodeError):
        _ = _peer(replace(_request(), sender_node="evil"))


def test_peer_evidence_cannot_be_reissued_by_dataclass_replace() -> None:
    peer = _peer(_request())
    assert "_verified" not in asdict(peer)
    assert not hasattr(peer, "_verified")
    with pytest.raises(ValueError, match="InitVar"):
        _ = replace(peer, generation=42)
    with pytest.raises(TypeError):
        _ = replace(peer, _verified=object())


def test_authorized_origin_is_bound_to_agent_audience_and_verified_owner() -> None:
    held = _verified(_origin("mba"))
    trust = _trust()
    peer = _peer(_request())
    proof = authorize_agent_origin(trust, peer, local_node="mini", held=held)
    assert proof.principal == f"agent:{AGENT}" and proof.peer is peer

    other_agent = _link(
        index=0,
        owner="mba",
        kind=LinkKind.ORIGIN,
        previous=None,
        signer=OPERATOR,
        agent=OTHER_AGENT,
    )
    other_held = verify_placement_chain(
        trust, held=PlacementPrefix(CLUSTER, OTHER_AGENT), chain=(other_agent,)
    )
    with pytest.raises(PeerContractError, match="another agent"):
        _ = authorize_agent_origin(trust, peer, local_node="mini", held=other_held)
    with pytest.raises(PeerContractError, match="another node"):
        _ = authorize_agent_origin(trust, peer, local_node="air", held=held)
    with pytest.raises(PeerContractError, match="owner node"):
        _ = authorize_agent_origin(
            trust, _peer(_request(sender="air")), local_node="mini", held=held
        )
    with pytest.raises(WrongClusterError):
        _ = authorize_agent_origin(
            trust, peer, local_node="mini", held=replace(held, cluster_id="other")
        )


def test_origin_uses_its_signed_generation_and_current_membership() -> None:
    origin = _origin("mini")
    held = _verified(origin, _handoff(origin, "mba"))
    trust = _trust()
    with pytest.raises(StaleOriginError):
        _ = authorize_agent_origin(trust, _peer(_request()), local_node="mini", held=held)
    with pytest.raises(UnprovenOriginError):
        _ = authorize_agent_origin(
            trust, _peer(_request(generation=5)), local_node="mini", held=held
        )
    current = _peer(_request(generation=1))
    assert authorize_agent_origin(trust, current, local_node="mini", held=held).peer is current
    newer = _verify_membership(
        _membership(version=2, previous=trust.revision, revoked=frozenset({"mba"})),
        held=trust.revision,
    )
    with pytest.raises(StaleMembershipError):
        _ = authorize_agent_origin(newer, current, local_node="mini", held=held)


def test_authority_storage_uses_lowercase_and_rejects_unknown_status() -> None:
    held = _verified(_origin())
    assert AuthorityState(held, AuthorityStatus("active")).writable
    assert AuthorityState(held, AuthorityStatus("frozen")).status is AuthorityStatus.FROZEN
    assert not AuthorityState(held, AuthorityStatus("relinquished")).writable
    with pytest.raises(ValueError):
        _ = AuthorityStatus("ACTIVE")
    with pytest.raises(ValueError):
        _ = AuthorityStatus("unknown")


def test_the_verifier_is_the_only_trust_source_and_the_adapter_rejects_malformed_input() -> None:
    document = _membership()
    with pytest.raises(InvalidSignatureError):
        _ = verify_membership(
            cluster_id=CLUSTER,
            operator_key=_public(KEYS["operator"]),
            document=document,
            held=None,
            verify=lambda _key, _message, _signature: False,
        )
    message = b"m"
    signature = KEYS["mini"].sign(message)
    assert verify_ed25519(_public(KEYS["mini"]), message, signature)
    assert not verify_ed25519(_public(KEYS["mini"]), message, signature[:-1])
    assert not verify_ed25519(b"short", message, signature)
    assert not verify_ed25519(_public(KEYS["air"]), message, signature)
