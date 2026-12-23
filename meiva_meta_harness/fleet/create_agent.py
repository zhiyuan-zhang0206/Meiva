"""Fleet peer routes for reading create-agent options and creating top-level user Agents."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from pydantic import BaseModel, ConfigDict

from base.api_contracts.host.create_agent import (
    CreateAgentMachineOptions,
    CreateAgentResult,
    CreateAgentSubmission,
    PeerCreateAgentRequest,
)
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_all, ask_owner
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.host.net.peer_exchange import CATALOGUE_CHECK_TIMEOUT_S, PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import PeerRead

CREATE_AGENT_OPTIONS_PEER_PATH = "/host-local/create-agent-options-peer"
CREATE_AGENT_PEER_PATH = "/host-local/create-agent-peer"
_OPTIONS_LIMIT = 512 << 10
_REQUEST_LIMIT = 16 << 10
_RESULT_LIMIT = 16 << 10
_JSON = "application/json"


class _EmptyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _error(status: int, message: str) -> tuple[int, bytes, str]:
    return status, PeerErrorReply(error=message).model_dump_json().encode("utf-8"), _JSON


async def pull_create_agent_options(
    exchange: AgentMessagePeerExchange | None,
    nodes: frozenset[str],
) -> PeerRead[CreateAgentMachineOptions]:
    return await ask_all(
        exchange,
        nodes,
        CREATE_AGENT_OPTIONS_PEER_PATH,
        b"{}",
        CreateAgentMachineOptions.model_validate_json,
        limit=_OPTIONS_LIMIT,
        timeout=CATALOGUE_CHECK_TIMEOUT_S,
    )


async def post_remote_create_agent(
    exchange: AgentMessagePeerExchange,
    target_node: str,
    *,
    ingress: str,
    submission: CreateAgentSubmission,
) -> CreateAgentResult:
    packet = PeerCreateAgentRequest(ingress=ingress, submission=submission)
    raw = await ask_owner(
        exchange,
        target_node,
        CREATE_AGENT_PEER_PATH,
        packet.model_dump_json().encode("utf-8"),
        limit=_RESULT_LIMIT,
        timeout=CATALOGUE_CHECK_TIMEOUT_S,
        total=False,
    )
    result = CreateAgentResult.model_validate_json(raw)
    if result.node != target_node:
        raise ValueError("Peer create-agent reply returned a different Host identity")
    return result


def create_agent_options_peer_route(
    read: Callable[[], Awaitable[CreateAgentMachineOptions]],
) -> PeerRoute:
    async def receive(raw: bytes) -> tuple[int, bytes, str]:
        try:
            _ = _EmptyRequest.model_validate_json(raw)
        except ValueError:
            return _error(400, "Invalid create-agent options request")
        try:
            reply = (await read()).model_dump_json().encode("utf-8")
        except (OSError, RuntimeError, ValueError):
            return _error(503, "Create-agent options are unavailable")
        if len(reply) > _OPTIONS_LIMIT:
            return _error(503, "Create-agent options exceed the reply limit")
        return 200, reply, _JSON

    return PeerRoute(CREATE_AGENT_OPTIONS_PEER_PATH, receive, 2048)


def create_agent_peer_route(
    node: str,
    known_hosts: frozenset[str],
    create: Callable[[CreateAgentSubmission], Awaitable[CreateAgentResult]],
) -> PeerRoute:
    async def receive(raw: bytes) -> tuple[int, bytes, str]:
        try:
            request = PeerCreateAgentRequest.model_validate_json(raw)
        except ValueError:
            return _error(400, "Invalid peer create-agent request")
        if request.ingress == node or request.ingress not in known_hosts:
            return _error(403, "Peer create-agent sender is not another known Host")
        if request.submission.machine != node:
            return _error(400, "Peer create-agent request targets another Host")
        try:
            result = await create(request.submission)
        except ValueError as exc:
            return _error(400, str(exc))
        except (OSError, RuntimeError):
            return _error(503, "Agent creation is unavailable on this Host")
        return 200, result.model_dump_json().encode("utf-8"), _JSON

    return PeerRoute(CREATE_AGENT_PEER_PATH, receive, _REQUEST_LIMIT)
