# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import Final

from base.api_contracts.runtime_event import MAX_SEQ

__all__ = [
    "AgentNumbering",
    "PeerContractError",
    "body_digest",
    "canonical_json",
]

_AGENT_NUMBER_SLOTS: Final = 16
_DIGEST: Final = re.compile(r"[a-f0-9]{64}")
_NODE_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")


class PeerContractError(ValueError): ...


class AgentNumberConflictError(PeerContractError): ...


def canonical_json(document: dict[str, object]) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "ascii"
    )


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


@dataclass(frozen=True, slots=True)
class AgentNumbering:
    source_sha256: str
    frozen_maximum: int
    slots: tuple[tuple[str, int], ...]

    def __post_init__(self) -> None:
        assignments = dict(self.slots)
        if (
            not _DIGEST.fullmatch(self.source_sha256)
            or type(self.frozen_maximum) is not int
            or not 0 <= self.frozen_maximum < MAX_SEQ
        ):
            raise PeerContractError("Agent numbering requires a frozen cut and valid maximum")
        if (
            not assignments
            or len(assignments) != len(self.slots)
            or len(set(assignments.values())) != len(assignments)
            or any(
                not _NODE_ID.fullmatch(node)
                or type(slot) is not int
                or not 0 <= slot < _AGENT_NUMBER_SLOTS
                for node, slot in self.slots
            )
        ):
            raise PeerContractError(
                "Agent numbering slots must be disjoint enrolled node assignments"
            )
        object.__setattr__(self, "slots", tuple(sorted(self.slots)))

    def wire_fields(self) -> dict[str, object]:
        return {
            "source_sha256": self.source_sha256,
            "frozen_maximum": self.frozen_maximum,
            "slots": sorted(self.slots),
        }

    def alias(self, node: str, ordinal: int) -> int:
        slot = dict(self.slots).get(node)
        if slot is None or type(ordinal) is not int or ordinal < 0:
            raise PeerContractError("Agent number requires an assigned slot and valid ordinal")
        alias = self.frozen_maximum + 1 + slot + _AGENT_NUMBER_SLOTS * ordinal
        if alias > MAX_SEQ:
            raise PeerContractError("Agent number slot is exhausted")
        return alias
