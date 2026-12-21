from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from uuid import UUID

import httpx
from pydantic import UUID7, BaseModel, ConfigDict, ValidationError

from base.api_contracts.conversation.live_chat import (
    ConversationStreamUnavailableError,
)
from base.daemon.http_transport import IteratorBody, RouteAnswer
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    DirectoryUnavailableError,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.conversation import (
    LocalConversation,
)
from meiva_meta_harness.fleet.listener import StreamPeerRoute
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError

_PATH = "/host-local/user-peer-stream"
_CONTENT = "text/event-stream"
_RESPONDER = "X-Meiva-Stream-Host"
_AGENT = "X-Meiva-Stream-Agent"


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ingress: str
    agent: UUID7
    after_rev: int | None = None


def _require_responder(headers: httpx.Headers, host: str, agent: UUID) -> None:
    if (
        headers.get(_RESPONDER) != host
        or headers.get(_AGENT) != str(agent)
        or headers.get("content-type") != _CONTENT
    ):
        raise ConversationStreamUnavailableError(503)


class ConversationEndpoint:
    def __init__(
        self,
        relay: UserRelay,
        local: LocalConversation,
    ) -> None:
        self.relay = relay
        self.local = local
        self.host = local.host

    @asynccontextmanager
    async def open(
        self, address: UUID | int, after_rev: int | None = None
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        agent = await self.local.agent(address)
        if self.relay.local.hosted_here(agent):
            async with self.local.open_local(agent, after_rev=after_rev) as frames:
                yield frames
            return
        directory, exchange = self.relay.directory, self.relay.exchange
        if directory is None or exchange is None:
            raise ConversationStreamUnavailableError(404)
        try:
            home = await directory.locate(agent)
        except DirectoryUnavailableError as exc:
            raise ConversationStreamUnavailableError(503) from exc
        if home is None:
            raise ConversationStreamUnavailableError(404)
        body = (
            _Request(ingress=self.host, agent=agent, after_rev=after_rev).model_dump_json().encode()
        )
        try:
            async with await exchange.stream_peer(home.node, _PATH, body) as response:
                _require_responder(response.headers, home.node, agent)
                yield response.aiter_bytes()
        except ConversationStreamUnavailableError:
            raise
        except PeerHTTPStatusError as exc:
            raise ConversationStreamUnavailableError(
                exc.status if exc.status in {403, 404, 409} else 503
            ) from exc
        except (OSError, ValueError) as exc:
            raise ConversationStreamUnavailableError(503) from exc

    async def receive(self, body: bytes) -> RouteAnswer:
        try:
            request = _Request.model_validate_json(body)
        except ValidationError:
            return 400, b'{"error":"invalid stream request"}', "application/json"
        if request.ingress == self.host or not self.relay.local.writes.is_known_host(
            request.ingress
        ):
            return 403, b'{"error":"unknown stream ingress"}', "application/json"
        async with AsyncExitStack() as stack:
            try:
                frames = await stack.enter_async_context(
                    self.local.open_local(request.agent, after_rev=request.after_rev)
                )
            except ConversationStreamUnavailableError as exc:
                return exc.status, b'{"error":"stream unavailable"}', "application/json"
            return (
                200,
                IteratorBody(frames, stack.pop_all().aclose),
                _CONTENT,
                {_RESPONDER: self.host, _AGENT: str(request.agent)},
            )

    def route(self) -> StreamPeerRoute:
        return StreamPeerRoute(_PATH, self.receive, 1024)
