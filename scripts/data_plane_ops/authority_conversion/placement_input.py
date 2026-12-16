from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from base.cluster.authority.peer_contract.authority import AuthorityStatus
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.placement import (
    LinkKind,
    PlacementLink,
    PlacementPrefix,
    verify_placement_chain,
)
from base.cluster.authority.peer_contract.placement_store import AgentAuthorityStore
from base.cluster.authority.peer_contract.trust import ClusterTrust, body_digest, verify_membership
from base.cluster.authority.peer_contract.wire import (
    decode_membership_document,
    decode_placement_link,
)
from scripts.data_plane_ops.authority_conversion.plan import identity_for_row
from scripts.data_plane_ops.authority_conversion.source import (
    CutError,
    FrozenCut,
    decode_json_object,
)

type Hex32Bytes = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _LegacyOwner(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    alias: Annotated[int, Field(gt=0)]
    # domain-owner-ok: frozen legacy cutover placement plan JSON schema
    owner_node: str


class _ReviewedPlacementPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    source_sha256: Hex32Bytes
    cluster_id: str
    operator_public_key: Hex32Bytes
    genesis_digest: Hex32Bytes
    membership_version: Annotated[int, Field(gt=0)]
    membership_digest: Hex32Bytes
    owners: list[_LegacyOwner]


@dataclass(frozen=True, slots=True)
class PlacementInputs:
    plan: Path
    sha256: str
    evidence_dir: Path


@dataclass(frozen=True, slots=True)
class VerifiedOrigins:
    plan_sha256: str
    trust: ClusterTrust
    links: dict[UUID, PlacementLink]

    def evidence_sha256(self, agent: UUID) -> str:
        link = self.links[agent]
        return body_digest(link.signing_bytes() + link.signature)


def _read_membership(plan: _ReviewedPlacementPlan, root: Path) -> ClusterTrust:
    operator_key = bytes.fromhex(plan.operator_public_key)
    trust: ClusterTrust | None = None
    for version in range(1, plan.membership_version + 1):
        document = decode_membership_document(
            (root / f"{version}.json").read_bytes(),
            (root / f"{version}.sig").read_bytes(),
        )
        if document.version != version:
            raise CutError(f"membership revision {version} has the wrong version")
        trust = verify_membership(
            cluster_id=plan.cluster_id,
            operator_key=operator_key,
            document=document,
            held=None if trust is None else trust.revision,
            verify=verify_ed25519,
        )
        if version == 1 and trust.revision.digest != plan.genesis_digest:
            raise CutError("membership genesis differs from the independently pinned digest")
    if trust is None or (trust.revision.version, trust.revision.digest) != (
        plan.membership_version,
        plan.membership_digest,
    ):
        raise CutError("membership head differs from the independently pinned revision")
    return trust


def _read_origin(
    *, trust: ClusterTrust, root: Path, alias: int, agent: UUID, expected_owner: str
) -> PlacementLink:
    try:
        link = decode_placement_link(
            (root / f"{agent}.json").read_bytes(), (root / f"{agent}.sig").read_bytes()
        )
        if link.kind is not LinkKind.ORIGIN or link.host_node != expected_owner:
            raise CutError("signed ORIGIN does not match the frozen legacy owner")
        _ = verify_placement_chain(
            trust, held=PlacementPrefix(trust.cluster_id, agent), chain=(link,)
        )
    except (OSError, ValueError) as exc:
        raise CutError(f"ORIGIN for legacy alias {alias}: {exc}") from exc
    return link


def prepare_origins(
    cut: FrozenCut, *, inputs: PlacementInputs, cluster_id: str, local_node: str
) -> VerifiedOrigins:
    content = inputs.plan.read_bytes()
    if sha256(content).hexdigest() != inputs.sha256:
        raise CutError("reviewed placement plan SHA-256 mismatch")
    plan = _ReviewedPlacementPlan.model_validate(decode_json_object(content))
    if (plan.source_sha256, plan.cluster_id) != (cut.sha256, cluster_id):
        raise CutError("placement plan belongs to a different source cut or target cluster")
    # domain-owner-ok: frozen legacy cutover placement plan JSON schema
    owners = {owner.alias: owner.owner_node for owner in plan.owners}
    agents = {
        row.agent_id: identity_for_row(cut, row).agent_uuid
        for row in cut.rows
        if row.table == "agents"
    }
    if len(owners) != len(plan.owners) or owners.keys() != agents.keys():
        raise CutError("placement plan must map every source alias exactly once")
    if any(owner != local_node for owner in owners.values()):
        raise CutError("all frozen legacy owners must match this staging node")
    trust = _read_membership(plan, inputs.evidence_dir / "membership")
    _ = trust.require_active(local_node)
    links = {
        agent: _read_origin(
            trust=trust,
            root=inputs.evidence_dir / "origins",
            alias=alias,
            agent=agent,
            expected_owner=owners[alias],
        )
        for alias, agent in agents.items()
    }
    return VerifiedOrigins(inputs.sha256, trust, links)


def verify_staged_origin(
    conn: Connection, *, authority: AgentAuthorityStore, origin: PlacementLink | None
) -> None:
    state, chain = authority.read_placement_evidence(conn)
    if origin is None and state.status is None and not chain:
        return
    if origin is not None and state.status is AuthorityStatus.RELINQUISHED and chain == (origin,):
        return
    raise CutError("destination authority does not match the expected inactive placement")


def stage_origin(
    conn: Connection, *, authority: AgentAuthorityStore, origins: VerifiedOrigins | None
) -> None:
    authority.create_schema(conn)
    origin = None
    if origins is not None:
        origin = origins.links[authority.agent]
        if authority.read(conn).status is None:
            authority.observe(conn, trust=origins.trust, chain=(origin,))
    verify_staged_origin(conn, authority=authority, origin=origin)
