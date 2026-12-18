# meiva:note
# `meiva agents ls` lists the whole cluster. The host the CLI asks answers with its own roster
# rows and every peer's (`/host-local/operator-peer-agents`), each peer bounded by the relay's
# roster deadline; each row names its node. A peer that refused, failed or ran out of time is
# named in `incomplete_nodes` instead of silently missing. A peer answers from its own cached
# roster (`RosterCache`), so the listing opens no agent database that did not change.

from collections.abc import Mapping, Sequence

from pydantic import JsonValue, TypeAdapter, ValidationError

from base.api_contracts.agent_roster import RosterAgent
from base.cluster.authority.peer_contract.trust import canonical_json
from base.daemon.health import RouteHandler

from ...peer.operator_relay import OperatorRelay, ReadAgentRows
from ..operator_contracts import JSONAnswer, operator_json

_ROSTER = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_ROSTER_ROUTE = ("POST", "/host-local/roster")

type RouteMap = Mapping[tuple[str, str], RouteHandler]


def agent_rows(payload: Mapping[str, JsonValue]) -> tuple[RosterAgent, ...]:
    """A host's own `/host-local/roster` rows as a peer sends them; a row that does not fit
    fails the listing with the row's agent named."""
    return tuple(_agent_row(row) for row in _ROWS.validate_python(payload.get("agents", [])))


def roster_row(row: Mapping[str, object]) -> dict[str, object]:
    """A roster row whose identity fields are checked and spelled as `RosterAgent` spells them."""
    identity = _agent_row(row).model_dump(mode="json")
    return {**row, **identity}


def _agent_row(row: Mapping[str, object]) -> RosterAgent:
    try:
        return RosterAgent.model_validate_json(canonical_json(dict(row)))
    except ValidationError as error:
        raise ValueError(f"roster row of agent {row.get('agent')} does not fit: {error}") from error


def local_agent_rows(read_local: RouteHandler) -> ReadAgentRows:
    async def read() -> tuple[RosterAgent, ...]:
        status, body, _ = await read_local(b"{}")
        if status != 200:
            raise ValueError(f"local roster answered {status}")
        return agent_rows(_ROSTER.validate_json(body))

    return read


def cluster_roster(read_local: RouteHandler, relay: OperatorRelay) -> RouteHandler:
    async def read(body: bytes) -> JSONAnswer:
        status, raw, content_type = await read_local(body)
        if status != 200:
            return status, raw, content_type
        local = _ROSTER.validate_json(raw)
        peers, failed = await relay.peer_agent_rows()
        merged = _merge(_ROWS.validate_python(local.get("agents", [])), peers)
        out: dict[str, object] = {**local, "agents": merged}
        if failed:
            out["incomplete_nodes"] = sorted(failed)
        return operator_json(200, out)

    return read


def with_cluster_roster(routes: RouteMap, relay: OperatorRelay | None) -> RouteMap:
    if relay is None:
        return routes
    return {**routes, _ROSTER_ROUTE: cluster_roster(routes[_ROSTER_ROUTE], relay)}


def _merge(
    local: Sequence[dict[str, JsonValue]], peers: Mapping[str, Sequence[RosterAgent]]
) -> list[JsonValue]:
    seen = {str(row.get("agent")) for row in local}
    merged: list[JsonValue] = list(local)
    for node in sorted(peers):
        for row in peers[node]:
            if str(row.agent) not in seen:
                seen.add(str(row.agent))
                merged.append(_ROSTER.validate_python(row.model_dump(mode="json")))
    return merged
