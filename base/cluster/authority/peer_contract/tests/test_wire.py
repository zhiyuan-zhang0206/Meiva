from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from base.cluster.authority.peer_contract.legacy_aliases import (
    legacy_alias_payload,
    verify_legacy_aliases,
)
from base.cluster.authority.peer_contract.placement import verify_placement_chain
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    CLUSTER,
    EMPTY,
    KEYS,
    cluster_trust,
    signed_handoff,
    signed_membership,
    signed_origin,
    signed_request,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    AgentNumbering,
    InvalidSignatureError,
    PeerContractError,
    RevokedNodeError,
    authenticate_peer,
    body_digest,
    canonical_json,
)
from base.cluster.authority.peer_contract.user_origin import ReadStateAction, UserOriginRequest
from base.cluster.authority.peer_contract.wire import (
    PeerWireError,
    decode_membership_document,
    decode_peer_request,
    decode_placement_link,
    decode_user_origin_request,
)
from base.db.sqlite.write import write_transaction


def test_legacy_aliases_are_bound_to_operator_cluster_and_source_cut() -> None:
    cut = "a" * 64
    payload = legacy_alias_payload(CLUSTER, cut, [(42, AGENT)])
    signature = KEYS["operator"].sign(payload)
    trust = cluster_trust()
    aliases = verify_legacy_aliases(trust, payload, signature, expected_cut=cut)
    assert aliases.by_alias == {42: AGENT} and aliases.by_agent == {AGENT: 42}
    with pytest.raises(PeerContractError, match="another cluster or frozen cut"):
        _ = verify_legacy_aliases(trust, payload, signature, expected_cut="b" * 64)
    wrong = legacy_alias_payload("elsewhere", cut, [(42, AGENT)])
    with pytest.raises(PeerContractError, match="another cluster or frozen cut"):
        _ = verify_legacy_aliases(trust, wrong, KEYS["operator"].sign(wrong), expected_cut=cut)
    with pytest.raises(InvalidSignatureError):
        _ = verify_legacy_aliases(trust, payload, KEYS["mini"].sign(payload), expected_cut=cut)
    with pytest.raises(InvalidSignatureError):
        _ = verify_legacy_aliases(trust, payload.replace(b"42", b"43"), signature, expected_cut=cut)


def test_even_operator_signed_legacy_aliases_reject_duplicates_and_noncanonical_bytes() -> None:
    cut = "a" * 64
    identical = {"agent": str(AGENT), "alias": 42}
    payload = canonical_json(
        {
            "cluster": CLUSTER,
            "source_sha256": cut,
            "domain": "meiva.legacy-agent-aliases.v1",
            "entries": [identical, identical],
        }
    )
    with pytest.raises(PeerContractError, match="one to one"):
        _ = verify_legacy_aliases(
            cluster_trust(), payload, KEYS["operator"].sign(payload), expected_cut=cut
        )
    altered = b" " + legacy_alias_payload(CLUSTER, cut, [(42, AGENT)])
    with pytest.raises(PeerContractError, match="canonical"):
        _ = verify_legacy_aliases(
            cluster_trust(), altered, KEYS["operator"].sign(altered), expected_cut=cut
        )


def test_membership_codec_preserves_canonical_signed_bytes_without_trusting_them() -> None:
    document = signed_membership(user_read_state_ingress=frozenset({"mba"}))
    payload = document.signing_bytes()
    decoded = decode_membership_document(payload, document.signature)
    assert decoded.signing_bytes() == payload and decoded.signature == document.signature
    assert verify_document(decoded).user_read_state_ingress == frozenset({"mba"})
    forgery = decode_membership_document(payload, b"\0" * 64)
    with pytest.raises(InvalidSignatureError):
        _ = verify_document(forgery)


def test_numbering_slots_are_signed_disjoint_and_permanent() -> None:
    def signed(numbering: AgentNumbering | None, version: int, previous: str | None):
        document = replace(
            signed_membership(),
            version=version,
            previous_digest=previous,
            agent_numbering=numbering,
        )
        return replace(document, signature=KEYS["operator"].sign(document.signing_bytes()))

    namespace = AgentNumbering("a" * 64, 100, (("mini", 0), ("air", 1)))
    first = signed(namespace, 1, None)
    trust = verify_document(decode_membership_document(first.signing_bytes(), first.signature))
    assert trust.revision.agent_numbering == AgentNumbering(
        "a" * 64, 100, (("air", 1), ("mini", 0))
    )
    assert [namespace.alias("mini", ordinal) for ordinal in range(3)] == [101, 117, 133]
    assert [namespace.alias("air", ordinal) for ordinal in range(3)] == [102, 118, 134]
    with pytest.raises(PeerContractError, match="disjoint"):
        _ = AgentNumbering("a" * 64, 100, (("mini", 1), ("air", 1)))
    with pytest.raises(PeerContractError, match="unenrolled"):
        _ = verify_document(signed(AgentNumbering("a" * 64, 100, (("unknown", 2),)), 1, None))

    extended = replace(namespace, slots=(*namespace.slots, ("mba", 2)))
    assert (
        verify_document(
            signed(extended, 2, trust.revision.digest), held=trust.revision
        ).revision.agent_numbering
        == extended
    )
    for incompatible in (
        None,
        replace(namespace, frozen_maximum=102),
        replace(namespace, slots=(("mini", 1), ("air", 0))),
    ):
        with pytest.raises(PeerContractError, match="cannot remove or reassign"):
            _ = verify_document(signed(incompatible, 2, trust.revision.digest), held=trust.revision)


def test_placement_and_peer_codecs_preserve_existing_signed_payloads() -> None:
    link = signed_origin()
    assert decode_placement_link(link.signing_bytes(), link.signature) == link
    request = signed_request()
    decoded = decode_peer_request(request.signing_bytes(), request.signature)
    assert request == decoded
    peer = authenticate_peer(
        cluster_trust(), decoded, audience_node="mini", action="inbox.accept", body=b"{}"
    )
    assert peer.node_id == "mba"
    forgery = decode_peer_request(request.signing_bytes(), b"\0" * 64)
    with pytest.raises(InvalidSignatureError):
        _ = authenticate_peer(
            cluster_trust(), forgery, audience_node="mini", action="inbox.accept", body=b"{}"
        )


def test_user_origin_codec_does_not_verify_or_reframe_the_existing_envelope() -> None:
    trust = cluster_trust()
    suggestion = UserOriginRequest(
        cluster_id=CLUSTER,
        ingress_node="mba",
        audience_node="mini",
        principal_kind="cluster",
        principal_subject="administrator",
        target_agent=AGENT,
        routed_generation=0,
        action=ReadStateAction.MARK,
        operation_key="read-state-op",
        body_digest=body_digest(b'{"action":"mark"}'),
        membership_version=trust.revision.version,
        membership_digest=trust.revision.digest,
        signature=b"",
    )
    request = replace(suggestion, signature=KEYS["mba"].sign(suggestion.signing_bytes()))
    assert decode_user_origin_request(request.signing_bytes(), request.signature) == request
    with pytest.raises(PeerWireError):
        _ = decode_peer_request(request.signing_bytes(), request.signature)


@pytest.mark.parametrize(
    "change",
    [
        (b'"sender":"mba"', b'"sender":"mba","sender":"mba"'),
        (b'"sender":"mba"', b'"sender": "mba"'),
        (b'"sender":"mba"', b'"sender":"mba","operator_key":"fake-root"'),
        (b'"generation":0', b'"generation":true'),
        (b'"generation":0', b'"generation":-1'),
        (b'"generation":0', b'"generation":9223372036854775808'),
        (b'"agent":"' + str(AGENT).encode(), b'"agent":"not-a-uuid'),
        (b'"meiva.peer-request.v1"', b'"meiva.other.v1"'),
    ],
)
def test_peer_codec_rejects_ambiguous_noncanonical_or_overflowing_payloads(
    change: tuple[bytes, bytes],
) -> None:
    request = signed_request()
    original = request.signing_bytes()
    malformed = original.replace(*change, 1)
    assert malformed != original
    with pytest.raises(PeerWireError):
        _ = decode_peer_request(malformed, request.signature)


def test_version_kind_and_signature_bounds_are_decoded_at_the_boundary() -> None:
    document = signed_membership()
    with pytest.raises(PeerWireError):
        _ = decode_membership_document(
            replace(document, version=2**63).signing_bytes(), document.signature
        )
    link = signed_origin()
    with pytest.raises(PeerWireError):
        _ = decode_placement_link(
            link.signing_bytes().replace(b'"ORIGIN"', b'"UNKNOWN"'), link.signature
        )
    with pytest.raises(PeerWireError):
        _ = decode_placement_link(link.signing_bytes(), link.signature[:-1])


@pytest.mark.parametrize("damage", ["payload", "signature", "owner", "head"])
def test_committed_placement_evidence_is_consistent_with_the_bound_store(
    tmp_path: Path, damage: str
) -> None:
    database = tmp_path / "agent.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    trust = cluster_trust()
    first = signed_origin()
    handoff = signed_handoff(first, "air")
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        store.create_schema(conn)
        state, empty = store.read_placement_evidence(conn)
        assert not state.placement.digests and empty == ()
        store.activate(conn, trust=trust, chain=(first,))
        store.observe(conn, trust=trust, chain=(first, handoff))
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        state, chain = store.read_placement_evidence(conn)
        assert state.placement.owner_node == "air" and state.placement.generation == 1
        assert state.placement.digests == (first.digest(), handoff.digest())
        assert chain == (first, handoff)
        assert verify_placement_chain(trust, held=EMPTY, chain=chain) == state.placement
        if damage == "payload":
            different = signed_handoff(first, "mba")
            _ = conn.execute(
                "UPDATE placement_link SET payload = ?, signature = ? WHERE generation = 1",
                (different.signing_bytes(), different.signature),
            )
        elif damage == "signature":
            _ = conn.execute(
                "UPDATE placement_link SET signature = ? WHERE generation = 0", (b"\0" * 64,)
            )
        elif damage == "owner":
            _ = conn.execute("UPDATE placement_link SET owner_node = 'mba' WHERE generation = 1")
        else:
            _ = conn.execute("UPDATE owner_authority SET generation = 0")
    with (
        write_transaction(database, darwin=False, timeout_s=0) as conn,
        pytest.raises(PeerContractError, match=r"committed|accepted placement head"),
    ):
        _ = store.read_placement_evidence(conn)


def test_accepted_placement_evidence_survives_signer_revocation(tmp_path: Path) -> None:
    database = tmp_path / "agent.db"
    store = AgentAuthorityStore(CLUSTER, AGENT, "mini")
    trust = cluster_trust()
    first = signed_origin()
    handoff = signed_handoff(first, "air")
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        store.create_schema(conn)
        store.activate(conn, trust=trust, chain=(first,))
        store.observe(conn, trust=trust, chain=(first, handoff))

    revoked = verify_document(
        signed_membership(version=2, previous=trust.revision, revoked=frozenset({"mini"})),
        held=trust.revision,
    )
    with write_transaction(database, darwin=False, timeout_s=0) as conn:
        state, chain = store.read_placement_evidence(conn)
        assert chain == (first, handoff)
        assert verify_placement_chain(revoked, held=state.placement, chain=chain) == state.placement
        with pytest.raises(RevokedNodeError):
            _ = verify_placement_chain(revoked, held=EMPTY, chain=chain)
