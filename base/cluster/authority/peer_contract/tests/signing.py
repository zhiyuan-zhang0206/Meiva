from __future__ import annotations

import uuid
from dataclasses import replace

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.trust import (
    OPERATOR,
    AuthenticatedPeer,
    ClusterTrust,
    MembershipDocument,
    MembershipRevision,
    NodeKey,
    PeerRequest,
    authenticate_peer,
    body_digest,
    verify_membership,
)

CLUSTER = "preview-a"
AGENT = uuid.UUID("0190a000-0000-7000-8000-000000000001")
OTHER_AGENT = uuid.UUID("0190a000-0000-7000-8000-000000000002")
EMPTY = PlacementPrefix(CLUSTER, AGENT)


def _key(name: str) -> Ed25519PrivateKey:
    return Ed25519PrivateKey.from_private_bytes(name.encode().ljust(32, b"\0"))


def public_key(key: Ed25519PrivateKey) -> bytes:
    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


KEYS = {name: _key(name) for name in ("operator", "mini", "air", "laptop-air", "evil")}


def signed_membership(
    *,
    cluster: str = CLUSTER,
    version: int = 1,
    previous: MembershipRevision | None = None,
    revoked: frozenset[str] = frozenset(),
    user_read_state_ingress: frozenset[str] = frozenset(),
    signer: str = "operator",
    nodes: tuple[NodeKey, ...] | None = None,
) -> MembershipDocument:
    if nodes is None:
        nodes = tuple(NodeKey(n, public_key(KEYS[n])) for n in ("mini", "air", "laptop-air"))
    previous_digest = None if previous is None else previous.digest
    unsigned = MembershipDocument(
        cluster, version, previous_digest, nodes, revoked, user_read_state_ingress, b""
    )
    return replace(unsigned, signature=KEYS[signer].sign(unsigned.signing_bytes()))


def verify_document(
    document: MembershipDocument, *, held: MembershipRevision | None = None
) -> ClusterTrust:
    return verify_membership(
        cluster_id=CLUSTER,
        operator_key=public_key(KEYS["operator"]),
        document=document,
        held=held,
        verify=verify_ed25519,
    )


def cluster_trust(*, revoked: frozenset[str] = frozenset()) -> ClusterTrust:
    return verify_document(signed_membership(revoked=revoked))


def signed_link(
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


def signed_origin(owner: str = "mini") -> PlacementLink:
    return signed_link(index=0, owner=owner, kind=LinkKind.ORIGIN, previous=None, signer=OPERATOR)


def signed_handoff(previous: PlacementLink, to: str, signer: str | None = None) -> PlacementLink:
    return signed_link(
        index=previous.generation + 1,
        owner=to,
        kind=LinkKind.HANDOFF,
        previous=previous,
        signer=signer or previous.owner_node,
    )


def verified_placement(*chain: PlacementLink) -> PlacementPrefix:
    return verify_placement_chain(cluster_trust(), held=EMPTY, chain=chain)


def signed_request(
    *,
    sender: str = "laptop-air",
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


def authenticated_request(
    request: PeerRequest, *, trust: ClusterTrust | None = None
) -> AuthenticatedPeer:
    return authenticate_peer(
        trust if trust is not None else cluster_trust(),
        request,
        audience_node="mini",
        action="inbox.accept",
        body=b"{}",
    )
