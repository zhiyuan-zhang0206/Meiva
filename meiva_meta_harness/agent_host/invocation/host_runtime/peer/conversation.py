from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from functools import partial
from uuid import UUID

import httpx
from pydantic import UUID7, BaseModel, ConfigDict, ValidationError

from base.api_contracts.conversation.live_chat import (
    ConversationDraft,
    ConversationStreamUnavailableError,
)
from base.daemon.http_transport import IteratorBody, RouteAnswer
from meiva_meta_harness.domain.inbox.host_write import (
    NotCurrentHostError,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError

from .directory import AmbiguousAgentAliasError, DirectoryUnavailableError
from .listener import StreamPeerRoute
from .live_chat import ConversationStreams
from .user_relay import UserRelay, local_host_scope

_PATH = "/host-local/user-peer-stream"
_CONTENT = "text/event-stream"
_RESPONDER = "X-Meiva-Stream-Host"
_AGENT = "X-Meiva-Stream-Agent"


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ingress: str
    agent: UUID7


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
        streams: ConversationStreams,
        resolve_alias: Callable[[int], Awaitable[UUID | None]],
        read_draft: Callable[[UUID], ConversationDraft | None],
    ) -> None:
        self.relay = relay
        self.streams = streams
        self.resolve_alias = resolve_alias
        self.read_draft = read_draft
        self.host = relay.writes.node.local_node

    @asynccontextmanager
    async def _local(self, agent: UUID) -> AsyncGenerator[AsyncIterator[bytes]]:
        def authorize() -> None:
            try:
                with self.relay.writes.local_turn_transaction(
                    agent, write=False, authorize=local_host_scope(self.host)
                ):
                    pass
            except NotCurrentHostError as exc:
                raise ConversationStreamUnavailableError(409) from exc
            except (PrincipalNotAuthorizedError, KeyError) as exc:
                raise ConversationStreamUnavailableError(404) from exc

        try:
            async with self.streams.subscribe(
                agent, partial(asyncio.to_thread, authorize), partial(self.read_draft, agent)
            ) as frames:
                yield frames
        except ConversationStreamUnavailableError:
            raise
        except ConnectionError as exc:
            raise ConversationStreamUnavailableError(503) from exc

    @asynccontextmanager
    async def open(self, address: UUID | int) -> AsyncGenerator[AsyncIterator[bytes]]:
        try:
            agent = await self.resolve_alias(address) if isinstance(address, int) else address
        except AmbiguousAgentAliasError as exc:
            raise ConversationStreamUnavailableError(409) from exc
        except DirectoryUnavailableError as exc:
            raise ConversationStreamUnavailableError(503) from exc
        if agent is None:
            raise ConversationStreamUnavailableError(404)
        if agent in self.relay.local_agents():
            async with self._local(agent) as frames:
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
        body = _Request(ingress=self.host, agent=agent).model_dump_json().encode()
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
        if request.ingress == self.host or not self.relay.writes.is_known_host(request.ingress):
            return 403, b'{"error":"unknown stream ingress"}', "application/json"
        async with AsyncExitStack() as stack:
            try:
                frames = await stack.enter_async_context(self._local(request.agent))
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
