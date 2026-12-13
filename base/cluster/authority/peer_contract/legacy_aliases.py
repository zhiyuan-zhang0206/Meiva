from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Annotated, Literal
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, ValidationError

from base.api_contracts.runtime_event import MAX_SEQ

from .trust import ClusterTrust, PeerContractError, body_digest, canonical_json, check_signature

type LegacyAgentAlias = Annotated[int, Field(gt=0, le=MAX_SEQ)]
type _SHA256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

_DOMAIN = "meiva.legacy-agent-aliases.v1"


class _Alias(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    alias: LegacyAgentAlias
    agent: UUID7


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    domain: Literal["meiva.legacy-agent-aliases.v1"]
    cluster: str
    source_sha256: _SHA256
    entries: tuple[_Alias, ...]


@dataclass(frozen=True, slots=True)
class LegacyAgentAliases:
    digest: str
    by_alias: Mapping[int, UUID]
    by_agent: Mapping[UUID, int]


def legacy_alias_payload(
    cluster: str, source_sha256: str, entries: Iterable[tuple[int, UUID]]
) -> bytes:
    payload = _Payload(
        domain=_DOMAIN,
        cluster=cluster,
        source_sha256=source_sha256,
        entries=tuple(_Alias(alias=alias, agent=agent) for alias, agent in sorted(entries)),
    )
    _check_unique(payload)
    return canonical_json(payload.model_dump(mode="json"))


def verify_legacy_aliases(
    trust: ClusterTrust, payload: bytes, signature: bytes, *, expected_cut: str
) -> LegacyAgentAliases:
    check_signature(trust.verify, trust.operator_key, payload, signature)
    try:
        document = _Payload.model_validate_json(payload)
    except ValidationError as exc:
        raise PeerContractError("invalid legacy Agent alias document") from exc
    _check_unique(document)
    ordered = tuple(sorted(document.entries, key=lambda entry: entry.alias))
    if ordered != document.entries or payload != canonical_json(document.model_dump(mode="json")):
        raise PeerContractError("legacy Agent alias document must be canonical")
    if (document.cluster, document.source_sha256) != (trust.cluster_id, expected_cut):
        raise PeerContractError("legacy Agent aliases belong to another cluster or frozen cut")
    return LegacyAgentAliases(
        digest=body_digest(payload),
        by_alias=MappingProxyType({entry.alias: entry.agent for entry in document.entries}),
        by_agent=MappingProxyType({entry.agent: entry.alias for entry in document.entries}),
    )


def _check_unique(document: _Payload) -> None:
    count = len(document.entries)
    if count != len({entry.alias for entry in document.entries}) or count != len(
        {entry.agent for entry in document.entries}
    ):
        raise PeerContractError("legacy Agent aliases must map aliases and UUIDs one to one")
