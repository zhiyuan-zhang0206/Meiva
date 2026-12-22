# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md

from __future__ import annotations

import hashlib
import json

__all__ = [
    "PeerContractError",
    "body_digest",
    "canonical_json",
]


class PeerContractError(ValueError): ...


def canonical_json(document: dict[str, object]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()
