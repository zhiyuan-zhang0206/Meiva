from __future__ import annotations

from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.domain.peer_contract.trust import (
    body_digest,
    canonical_json,
)


def test_canonical_json_and_body_digest_are_stable() -> None:
    document: dict[str, object] = {"b": 1, "a": ["x", "y"]}
    assert canonical_json(document) == b'{"a":["x","y"],"b":1}'
    assert body_digest(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_cluster_is_a_plain_identifier() -> None:
    assert CLUSTER == "preview-a"
