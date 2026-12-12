from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from uuid import UUID

import pytest

from base.agents.inbox.owner_write import NotCurrentOwnerError
from base.agents.incarnation.identity import (
    AgentDirectoryEntry,
    AgentIdentity,
    AmbiguousAliasError,
    AmbiguousLabelError,
    resolve_agent_target,
)
from base.cluster.authority.peer_contract.placement import (
    BrokenPlacementChainError,
    PlacementConflictError,
    PlacementLink,
    PlacementPrefix,
    StaleRedirectError,
)
from base.cluster.authority.peer_contract.tests.signing import (
    AGENT,
    EMPTY,
    KEYS,
    OTHER_AGENT,
    signed_handoff,
    signed_membership,
    signed_origin,
    verified_placement,
    verify_document,
)
from base.cluster.authority.peer_contract.trust import (
    ClusterTrust,
    InvalidSignatureError,
    RevokedNodeError,
    UserIngressNotAuthorizedError,
    body_digest,
)
from base.cluster.authority.peer_contract.user_origin import (
    AuthorizedUserOrigin,
    ReadStateAction,
    UserOriginRequest,
    UserOriginScopeError,
    canonical_read_state_body,
)
from gateway.agents.to_user.node_read_commands import dispatch_publication_read_state


@dataclass
class Calls:
    signed: list[UserOriginRequest] = field(default_factory=list)
    local: list[AuthorizedUserOrigin] = field(default_factory=list)
    remote: list[AuthorizedUserOrigin] = field(default_factory=list)
    granted: bool = True
    issuer: str = "mini"
    key: str = "mini"
    generation_offset: int = 0
    fail_local: bool = False

    def sign(
        self, route: PlacementPrefix, *, trust: ClusterTrust
    ) -> tuple[UserOriginRequest, bytes]:
        assert route.owner_node is not None
        body = canonical_read_state_body(ReadStateAction.MARK)
        unsigned = UserOriginRequest(
            trust.cluster_id,
            self.issuer,
            route.owner_node,
            "cluster",
            "administrator",
            route.agent,
            route.generation + self.generation_offset,
            ReadStateAction.MARK,
            "read-once",
            body_digest(body),
            trust.revision.version,
            trust.revision.digest,
            b"",
        )
        request = replace(unsigned, signature=KEYS[self.key].sign(unsigned.signing_bytes()))
        self.signed.append(request)
        return request, body

    def write(self, command: AuthorizedUserOrigin) -> str:
        self.local.append(command)
        if self.fail_local:
            raise NotCurrentOwnerError("handoff won")
        return "applied"

    def enqueue(self, command: AuthorizedUserOrigin) -> str:
        self.remote.append(command)
        return "queue-port-result"

    def dispatch(
        self,
        chain: Sequence[PlacementLink],
        *,
        target: UUID = AGENT,
        held: PlacementPrefix = EMPTY,
        revoked: frozenset[str] = frozenset(),
    ) -> str:
        trust = verify_document(
            signed_membership(
                revoked=revoked,
                user_read_state_ingress=frozenset({"mini", "laptop-air"}) if self.granted else frozenset(),
            )
        )
        return dispatch_publication_read_state(
            target,
            local_node="mini",
            trust=trust,
            held=held,
            chain=chain,
            sign_command=partial(self.sign, trust=trust),
            write_local=self.write,
            enqueue_remote=self.enqueue,
        )


def test_local_signed_placement_selects_only_the_owner_writer() -> None:
    calls = Calls()
    assert calls.dispatch((signed_origin("mini"),)) == "applied"
    assert calls.signed == [proof.request for proof in calls.local]
    assert len(calls.local) == 1 and not calls.remote
    assert calls.local[0].request.target_agent == AGENT
    assert calls.local[0].request.routed_generation == 0


def test_verified_remote_route_selects_only_the_queue_port() -> None:
    calls = Calls()
    assert calls.dispatch((signed_origin("air"),)) == "queue-port-result"
    assert calls.signed == [proof.request for proof in calls.remote]
    assert len(calls.remote) == 1 and not calls.local
    assert calls.remote[0].request.audience_node == "air"


def test_denied_user_origin_reaches_neither_writer() -> None:
    calls = Calls(granted=False)
    with pytest.raises(UserIngressNotAuthorizedError):
        _ = calls.dispatch((signed_origin("air"),))
    assert not calls.local and not calls.remote


def test_user_origin_signature_is_checked_before_the_queue_port() -> None:
    calls = Calls(key="evil")
    with pytest.raises(InvalidSignatureError):
        _ = calls.dispatch((signed_origin("air"),))
    assert len(calls.signed) == 1 and not calls.local and not calls.remote


@pytest.mark.parametrize(
    ("issuer", "key", "generation_offset"), [("mini", "mini", 1), ("laptop-air", "laptop-air", 0)]
)
def test_valid_signature_for_another_ingress_or_generation_is_rejected(
    issuer: str, key: str, generation_offset: int
) -> None:
    calls = Calls(issuer=issuer, key=key, generation_offset=generation_offset)
    with pytest.raises(UserOriginScopeError):
        _ = calls.dispatch((signed_origin("air"),))
    assert len(calls.signed) == 1 and not calls.local and not calls.remote


@pytest.mark.parametrize("revoked", ["mini", "air"])
def test_revocation_refuses_known_placement_before_authorizing(revoked: str) -> None:
    calls = Calls()
    origin = signed_origin("air")
    with pytest.raises(RevokedNodeError):
        _ = calls.dispatch((origin,), held=verified_placement(origin), revoked=frozenset({revoked}))
    assert not calls.signed and not calls.local and not calls.remote


def test_unsigned_other_agent_or_stale_placement_reaches_neither_writer() -> None:
    origin = signed_origin("mini")
    handoff = signed_handoff(origin, "air")
    calls = Calls()
    with pytest.raises(InvalidSignatureError):
        _ = calls.dispatch((replace(origin, owner_node="air"),))
    with pytest.raises(BrokenPlacementChainError):
        _ = calls.dispatch((origin,), target=OTHER_AGENT)
    with pytest.raises(StaleRedirectError):
        _ = calls.dispatch((origin,), held=verified_placement(origin, handoff))
    with pytest.raises(PlacementConflictError):
        _ = calls.dispatch(
            (origin, signed_handoff(origin, "laptop-air")), held=verified_placement(origin, handoff)
        )
    assert not calls.signed and not calls.local and not calls.remote


def test_fixed_target_survives_handoff_and_label_reassignment() -> None:
    calls = Calls(fail_local=True)
    directory = [AgentDirectoryEntry(AgentIdentity(AGENT, 9600), "worker", "mini")]
    target = resolve_agent_target("worker", directory, ambiguous_aliases=frozenset())
    origin = signed_origin("mini")
    with pytest.raises(NotCurrentOwnerError, match="handoff won"):
        _ = calls.dispatch((origin,), target=target)
    assert not calls.remote

    directory[0] = AgentDirectoryEntry(AgentIdentity(OTHER_AGENT, 9601), "worker", "laptop-air")
    assert resolve_agent_target("worker", directory, ambiguous_aliases=frozenset()) != target
    assert (
        calls.dispatch((origin, signed_handoff(origin, "air")), target=target)
        == "queue-port-result"
    )
    [first] = calls.local
    [second] = calls.remote
    assert first.request.target_agent == second.request.target_agent == AGENT
    assert (first.request.routed_generation, second.request.routed_generation) == (0, 1)
    assert first.request.operation_key == second.request.operation_key
    assert (first.principal, first.body) == (second.principal, second.body)


def test_resolver_refuses_ambiguous_targets_before_dispatch() -> None:
    directory = [
        AgentDirectoryEntry(AgentIdentity(AGENT, 9600), "worker", "mini"),
        AgentDirectoryEntry(AgentIdentity(OTHER_AGENT, 9601), "worker", "air"),
    ]
    with pytest.raises(AmbiguousAliasError):
        _ = resolve_agent_target("#9600", directory, ambiguous_aliases=frozenset({9600}))
    with pytest.raises(AmbiguousLabelError):
        _ = resolve_agent_target("worker", directory, ambiguous_aliases=frozenset())
    assert resolve_agent_target(AGENT, directory, ambiguous_aliases=frozenset({9600})) == AGENT
