from __future__ import annotations

import pytest

from base.api_contracts.runtime_event import MAX_SEQ
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.cluster.authority.peer_contract.trust import (
    AgentNumbering,
    PeerContractError,
    body_digest,
    canonical_json,
)


def test_canonical_json_and_body_digest_are_stable() -> None:
    document: dict[str, object] = {"b": 1, "a": ["x", "y"]}
    assert canonical_json(document) == b'{"a":["x","y"],"b":1}'
    assert body_digest(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_agent_numbering_binds_disjoint_slots_and_allocates_aliases() -> None:
    numbering = AgentNumbering("a" * 64, 100, (("mini", 0), ("air", 1)))
    assert numbering.wire_fields() == {
        "source_sha256": "a" * 64,
        "frozen_maximum": 100,
        "slots": [("air", 1), ("mini", 0)],
    }
    assert numbering.alias("mini", 0) == 101
    assert numbering.alias("air", 0) == 102
    assert numbering.alias("mini", 1) == 117
    with pytest.raises(PeerContractError):
        _ = numbering.alias("laptop-air", 0)
    with pytest.raises(PeerContractError):
        _ = numbering.alias("mini", -1)
    with pytest.raises(PeerContractError):
        _ = numbering.alias("mini", MAX_SEQ)


@pytest.mark.parametrize(
    "fields",
    [
        ("xyz", 100, (("mini", 0),)),
        ("a" * 64, True, (("mini", 0),)),
        ("a" * 64, -1, (("mini", 0),)),
        ("a" * 64, MAX_SEQ, (("mini", 0),)),
        ("a" * 64, 100, ()),
        ("a" * 64, 100, (("mini", 0), ("air", 0))),
        ("a" * 64, 100, (("mini", 0), ("mini", 1))),
        ("a" * 64, 100, (("mini", 16),)),
    ],
)
def test_agent_numbering_rejects_invalid_assignments(fields: tuple[object, ...]) -> None:
    with pytest.raises(PeerContractError):
        _ = AgentNumbering(*fields)  # type: ignore[arg-type]


def test_cluster_is_a_plain_identifier() -> None:
    assert CLUSTER == "preview-a"
