"""Local activity evidence and one bounded cluster activity read."""

from collections.abc import Awaitable, Callable
from sqlite3 import Error as SQLiteError

from base.db.sqlite.write import WriteConnectionRejectedError
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.activity_contracts import (
    ActivityRequest,
    ActivitySnapshot,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_all
from meiva_meta_harness.fleet.listener import PeerRoute
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import PeerRead

ACTIVITY_PEER_PATH = "/host-local/activity-peer"
_REPLY_LIMIT = 8 << 20
_JSON = "application/json"


async def pull_activity(
    exchange: AgentMessagePeerExchange | None,
    nodes: frozenset[str],
    request: ActivityRequest,
) -> PeerRead[ActivitySnapshot]:
    def decode(raw: bytes) -> ActivitySnapshot:
        result = ActivitySnapshot.model_validate_json(raw)
        if (result.as_of, result.hours) != (request.as_of, request.hours):
            raise ValueError("Peer activity reply has a different window")
        return result

    return await ask_all(
        exchange,
        nodes,
        ACTIVITY_PEER_PATH,
        request.model_dump_json().encode(),
        decode,
        limit=_REPLY_LIMIT,
    )


def activity_peer_route(
    node: str,
    known_hosts: frozenset[str],
    read: Callable[[ActivityRequest], Awaitable[ActivitySnapshot]],
) -> PeerRoute:
    def error(status: int, message: str) -> tuple[int, bytes, str]:
        return status, PeerErrorReply(error=message).model_dump_json().encode(), _JSON

    async def receive(raw: bytes) -> tuple[int, bytes, str]:
        try:
            request = ActivityRequest.model_validate_json(raw)
        except ValueError:
            return error(400, "Invalid peer activity request")
        if request.ingress == node or request.ingress not in known_hosts:
            return error(403, "Peer activity sender is not another known Host")
        try:
            reply = (await read(request)).model_dump_json().encode()
        except (
            NotCurrentHostError,
            OSError,
            SQLiteError,
            ValueError,
            WriteConnectionRejectedError,
        ):
            return error(503, "Host activity is unavailable")
        if len(reply) > _REPLY_LIMIT:
            return error(503, "Host activity exceeds the reply limit")
        return 200, reply, _JSON

    return PeerRoute(ACTIVITY_PEER_PATH, receive, 2048)
