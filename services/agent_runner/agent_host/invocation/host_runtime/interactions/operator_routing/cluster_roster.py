# meiva:note
# `meiva agents ls` lists the whole cluster. The host the CLI asks answers with its own roster
# rows and every peer's (`/host-local/operator-peer-agents`), each peer bounded by the relay's
# roster deadline; each row names its node. A peer that refused, failed or ran out of time is
# named in `incomplete_nodes` instead of silently missing. A peer answers from its own cached
# roster (`RosterCache`), so the listing opens no agent database that did not change.

from collections.abc import Awaitable, Callable, Mapping, Sequence

from base.api_contracts.agent_roster import RosterAgent
from base.daemon.health import RouteHandler

from ...config import StrictJSON
from ...peer.operator_relay import OperatorRelay
from ..operator_contracts import JSONAnswer, operator_json

type LocalRoster = tuple[list[tuple[RosterAgent, dict[str, object]]], list[str]]


def cluster_roster(
    read_local: Callable[[], Awaitable[LocalRoster]], relay: OperatorRelay | None
) -> RouteHandler:
    async def read(body: bytes) -> JSONAnswer:
        _ = StrictJSON.model_validate_json(body)
        local, archived = await read_local()
        peers, failed = ({}, set[str]()) if relay is None else await relay.peer_agent_rows()
        payload: dict[str, object] = {"agents": _merge(local, peers)}
        if archived:
            payload["archived_agents"] = archived
        if failed:
            payload["incomplete_nodes"] = sorted(failed)
        return operator_json(200, payload)

    return read


def _merge(
    local: Sequence[tuple[RosterAgent, dict[str, object]]],
    peers: Mapping[str, Sequence[RosterAgent]],
) -> list[dict[str, object]]:
    seen = {row.agent for row, _ in local}
    agents = [{**details, **row.model_dump(mode="json")} for row, details in local]
    for node in sorted(peers):
        for row in peers[node]:
            if row.agent not in seen:
                seen.add(row.agent)
                agents.append(row.model_dump(mode="json"))
    return agents
