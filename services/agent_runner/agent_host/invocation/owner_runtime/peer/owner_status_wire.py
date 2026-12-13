from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.cluster.authority.peer_contract.trust import body_digest, canonical_json

type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class OwnerStatusChallenge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    domain: Literal[
        "meiva.owner-status.challenge.v1", "meiva.subscription-balances.challenge.v1"
    ] = "meiva.owner-status.challenge.v1"
    cluster: str
    membership: _Digest
    sender: str
    audience: str
    nonce: _Digest
    issued_at: AwareDatetime

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


class SignedOwnerStatus(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)

    payload: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


def reply_message(payload: bytes) -> bytes:
    return canonical_json(
        {"domain": "meiva.owner-status.reply.v1", "request": body_digest(payload)}
    )


def balances_reply_message(challenge: bytes, payload: bytes) -> bytes:
    return canonical_json(
        {
            "domain": "meiva.subscription-balances.reply.v1",
            "request": body_digest(challenge),
            "response": body_digest(payload),
        }
    )
