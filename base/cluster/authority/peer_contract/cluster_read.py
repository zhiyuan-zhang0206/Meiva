# meiva:link base/cluster/docs/peer-contract.md

from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import UUID7, BaseModel, ConfigDict, Field, ValidationError, model_validator

from base.cluster.authority.peer_contract.placement import PlacementPrefix, verify_placement_chain
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    PeerContractError,
    StaleMembershipError,
    body_digest,
    canonical_json,
    check_signature,
)
from base.cluster.authority.peer_contract.wire import decode_placement_link

type ReadKind = Literal["agents", "collaboration", "schedules", "schedule"]
type ReadStream = Literal["agents", "collaboration", "schedules"]
type Counter = Annotated[int, Field(ge=0, le=2**63 - 1)]
type PositiveID = Annotated[int, Field(gt=0, le=2**63 - 1)]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type SignatureHex = Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]
type Scalar = str | int | bool | None
type HeldPlacement = Callable[[UUID], PlacementPrefix | None]

_AGENT_FIELDS = frozenset(
    {
        "agent_id",
        "label",
        "status",
        "spawner",
        "machine",
        "original_machine",
        "last_active_at",
        "display_to_user",
    }
)
_SCHEDULE_FIELDS = frozenset(
    {
        "id",
        "name",
        "description",
        "enabled",
        "status",
        "last_error",
        "created_at",
        "updated_at",
        "machine",
        "owner_agent_id",
        "created_by_agent_id",
        "trigger_kind",
        "run_at",
        "cron_expr",
        "interval_seconds",
        "timezone",
        "timeout_seconds",
        "next_launch_at",
    }
)


class ClusterReadError(PeerContractError): ...


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    def wire(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


def _omit_unset(value: object) -> bool:
    return value is None


class CollaborationSearch(_Wire):
    display_to_user: bool | None = None
    query: Annotated[str, Field(max_length=200)] = ""
    before_id: PositiveID | None = None
    limit: Annotated[int, Field(ge=1, le=200)] = 100


class ClusterReadQuery(_Wire):
    kind: ReadKind
    schedule_id: PositiveID | None = None
    search: CollaborationSearch | None = Field(default=None, exclude_if=_omit_unset)

    @model_validator(mode="after")
    def validate_scope(self) -> Self:
        if (self.kind == "schedule") != (self.schedule_id is not None):
            raise ValueError("single schedule read requires exactly one schedule ID")
        if (self.kind == "collaboration") != (self.search is not None):
            raise ValueError("collaboration reads require a bounded directory search")
        return self

    @property
    def stream(self) -> ReadStream:
        return self.kind if self.kind in ("agents", "collaboration") else "schedules"


class SignedPlacement(_Wire):
    payload: str
    signature: SignatureHex


class OwnerPlacementEvidence(_Wire):
    agent: UUID7
    links: Annotated[tuple[SignedPlacement, ...], Field(min_length=1)]


class OwnerReadScope(_Wire):
    agent: UUID7 | None
    generation: Counter
    revision: Counter
    paused: bool = False

    @model_validator(mode="after")
    def validate_custody(self) -> Self:
        if (self.agent is None and self.generation != 0) or (
            self.agent is not None and self.paused
        ):
            raise ValueError("machine-only pause and Agent generations must not overlap")
        return self


class OwnerReadRow(_Wire):
    agent: UUID7 | None
    generation: Counter
    values: dict[str, Scalar]


class OwnerReadPage(_Wire):
    roster_digest: Digest | None = Field(default=None, exclude_if=_omit_unset)
    scopes: tuple[OwnerReadScope, ...]
    rows: tuple[OwnerReadRow, ...]
    placements: tuple[OwnerPlacementEvidence, ...]


class NodeReadRequest(_Wire):
    domain: Literal["meiva.cluster-read-request.v1"] = "meiva.cluster-read-request.v1"
    cluster: str
    sender: str
    audience: str
    version: Counter
    membership: Digest
    nonce: Digest
    query: ClusterReadQuery


class _NodeReadReply(_Wire):
    domain: Literal["meiva.cluster-read-reply.v1"] = "meiva.cluster-read-reply.v1"
    cluster: str
    sender: str
    audience: str
    version: Counter
    membership: Digest
    request: Digest
    page: OwnerReadPage


class SignedClusterRead(_Wire):
    payload: str
    signature: SignatureHex

    @classmethod
    def sign(cls, model: _Wire, signer: Callable[[bytes], bytes]) -> Self:
        payload = model.wire()
        return cls(payload=payload.decode("utf-8"), signature=signer(payload).hex())


@dataclass(frozen=True, slots=True)
class VerifiedOwnerReadPage:
    node: str
    page: OwnerReadPage
    placements: tuple[PlacementPrefix, ...]


def _require_membership(
    trust: ClusterTrust, *, cluster: str, version: int, membership: str
) -> None:
    if (cluster, version, membership) != (
        trust.cluster_id,
        trust.revision.version,
        trust.revision.digest,
    ):
        raise StaleMembershipError("cluster read requires the identical signed membership revision")


def _open_message[Message: _Wire](signed: SignedClusterRead, model: type[Message]) -> Message:
    try:
        result = model.model_validate_json(signed.payload)
    except ValidationError as exc:
        raise ClusterReadError("invalid cluster read message") from exc
    if result.wire() != signed.payload.encode("utf-8"):
        raise ClusterReadError("cluster read message must be canonical")
    return result


def create_cluster_read_request(
    trust: ClusterTrust, node: str, audience: str, query: ClusterReadQuery, nonce: str
) -> NodeReadRequest:
    _ = trust.require_active(node)
    _ = trust.require_active(audience)
    return NodeReadRequest(
        cluster=trust.cluster_id,
        sender=node,
        audience=audience,
        version=trust.revision.version,
        membership=trust.revision.digest,
        nonce=nonce,
        query=query,
    )


def verify_cluster_read_request(
    trust: ClusterTrust, signed: SignedClusterRead, *, node: str, allowed: frozenset[str]
) -> NodeReadRequest:
    request = _open_message(signed, NodeReadRequest)
    _require_membership(
        trust, cluster=request.cluster, version=request.version, membership=request.membership
    )
    if request.audience != node or request.sender not in allowed:
        raise ClusterReadError("cluster read request is outside the approved node scope")
    _ = trust.require_active(node)
    check_signature(
        trust.verify,
        trust.require_active(request.sender),
        request.wire(),
        bytes.fromhex(signed.signature),
    )
    return request


def sign_cluster_read_reply(
    trust: ClusterTrust,
    request: NodeReadRequest,
    page: OwnerReadPage,
    sign: Callable[[bytes], bytes],
    *,
    held_placement: HeldPlacement | None = None,
) -> SignedClusterRead:
    _require_membership(
        trust, cluster=request.cluster, version=request.version, membership=request.membership
    )
    _ = trust.require_active(request.sender)
    _ = verify_owner_read_page(
        trust, request.audience, request.query, page, held_placement=held_placement
    )
    reply = _NodeReadReply(
        cluster=request.cluster,
        sender=request.audience,
        audience=request.sender,
        version=request.version,
        membership=request.membership,
        request=body_digest(request.wire()),
        page=page,
    )
    return SignedClusterRead.sign(reply, sign)


def verify_cluster_read_reply(
    trust: ClusterTrust,
    request: NodeReadRequest,
    signed: SignedClusterRead,
    *,
    held_placement: HeldPlacement | None = None,
) -> VerifiedOwnerReadPage:
    reply = _open_message(signed, _NodeReadReply)
    _require_membership(
        trust, cluster=reply.cluster, version=reply.version, membership=reply.membership
    )
    if (reply.sender, reply.audience, reply.request) != (
        request.audience,
        request.sender,
        body_digest(request.wire()),
    ):
        raise ClusterReadError("cluster read reply does not bind this exact request")
    check_signature(
        trust.verify,
        trust.require_active(reply.sender),
        reply.wire(),
        bytes.fromhex(signed.signature),
    )
    return verify_owner_read_page(
        trust, reply.sender, request.query, reply.page, held_placement=held_placement
    )


def _placement_prefixes(
    trust: ClusterTrust, node: str, page: OwnerReadPage, held_placement: HeldPlacement | None
) -> dict[UUID, PlacementPrefix]:
    placements: dict[UUID, PlacementPrefix] = {}
    for proof in page.placements:
        if proof.agent in placements:
            raise ClusterReadError("cluster read placement appears twice")
        held = None if held_placement is None else held_placement(proof.agent)
        if held is None:
            held = PlacementPrefix(trust.cluster_id, proof.agent)
        if held.agent != proof.agent:
            raise ClusterReadError("cluster read durable placement has another Agent identity")
        prefix = verify_placement_chain(
            trust,
            held=held,
            chain=tuple(
                decode_placement_link(link.payload.encode(), bytes.fromhex(link.signature))
                for link in proof.links
            ),
        )
        if prefix.owner_node != node or prefix.generation < held.generation:
            raise ClusterReadError("cluster read placement is stale or belongs to another node")
        placements[proof.agent] = prefix
    return placements


def public_row_id(node: str, query: ClusterReadQuery, row: OwnerReadRow) -> int:
    agent_rows = query.stream in ("agents", "collaboration")
    fields = _AGENT_FIELDS if agent_rows else _SCHEDULE_FIELDS
    ident = row.values.get("agent_id" if agent_rows else "id")
    if type(ident) is not int or not 0 < ident <= 2**63 - 1:
        raise ClusterReadError("cluster read row has no valid public identifier")
    if not row.values.keys() <= fields or row.values.get("machine") != node:
        raise ClusterReadError("cluster read row is outside its public field or owner scope")
    if query.schedule_id is not None and ident != query.schedule_id:
        raise ClusterReadError("single schedule response contains another schedule")
    return ident


def _verify_page_scope(query: ClusterReadQuery, page: OwnerReadPage) -> None:
    search = query.search
    if (search is None) != (page.roster_digest is None):
        raise ClusterReadError("cluster read has a different roster coverage scope")
    if search is not None and len(page.rows) > search.limit + 1:
        raise ClusterReadError("collaboration page exceeds its requested bound")


def verify_owner_read_page(
    trust: ClusterTrust,
    node: str,
    query: ClusterReadQuery,
    page: OwnerReadPage,
    *,
    held_placement: HeldPlacement | None = None,
) -> VerifiedOwnerReadPage:
    _ = trust.require_active(node)
    _verify_page_scope(query, page)
    scopes = {scope.agent: scope for scope in page.scopes}
    placements = _placement_prefixes(trust, node, page, held_placement)
    if len(scopes) != len(page.scopes) or placements.keys() != scopes.keys() - {None}:
        raise ClusterReadError("cluster read scopes and placements do not cover the same agents")
    if any(scopes[agent].generation != prefix.generation for agent, prefix in placements.items()):
        raise ClusterReadError("cluster read scope has a stale placement generation")
    if None not in scopes:
        raise ClusterReadError("cluster read lacks a machine coverage scope")
    ids: set[int] = set()
    directory_agents: set[UUID] = set()
    for row in page.rows:
        scope = scopes.get(row.agent)
        if scope is None or scope.generation != row.generation:
            raise ClusterReadError(
                "cluster read row is missing its scope or uses a stale generation"
            )
        if query.stream in ("agents", "collaboration"):
            if row.agent is None or row.agent in directory_agents:
                raise ClusterReadError("Agent directory row requires one unique Agent scope")
            directory_agents.add(row.agent)
        ident = public_row_id(node, query, row)
        if ident in ids:
            raise ClusterReadError("cluster read page repeats a public identifier")
        ids.add(ident)
    return VerifiedOwnerReadPage(node, page, tuple(placements.values()))
