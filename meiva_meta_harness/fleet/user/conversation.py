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
from meiva_meta_harness.domain.to_user.file_watch import MAX_WATCH_CHARS, WatchTarget
from meiva_meta_harness.fleet.agents.agent_message_http import (
    AgentMessagePeerExchange,
    stream_body,
)
from meiva_meta_harness.fleet.listener import StreamPeerRoute
from meiva_meta_harness.fleet.user.user_relay import UserRelay
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError

_PATH = "/host-local/user-peer-stream"
_CONTENT = "text/event-stream"
_RESPONDER = "X-Meiva-Stream-Host"
_AGENT = "X-Meiva-Stream-Agent"
# The watched files and the rest of the request.
_REQUEST_LIMIT = 2 * MAX_WATCH_CHARS


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ingress: str
    agent: UUID7
    after_rev: int | None = None
    watch: tuple[WatchTarget, ...] = ()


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
        self,
        address: UUID | int,
        after_rev: int | None = None,
        hint: str | None = None,
        watch: tuple[WatchTarget, ...] = (),
    ) -> AsyncGenerator[AsyncIterator[bytes]]:
        agent = await self.local.agent(address)
        if self.relay.local.hosted_here(agent):
            async with self.local.open_local(agent, after_rev=after_rev, watch=watch) as frames:
                yield frames
            return
        directory, exchange = self.relay.directory, self.relay.exchange
        if directory is None or exchange is None:
            raise ConversationStreamUnavailableError(404)
        request = _Request(ingress=self.host, agent=agent, after_rev=after_rev, watch=watch)
        body = request.model_dump_json().encode()
        try:
            async with AsyncExitStack() as stack:
                home, response = await self._enter_at_home(stack, exchange, agent, body, hint)
                _require_responder(response.headers, home, agent)
                yield stream_body(response)
        except ConversationStreamUnavailableError:
            raise
        except DirectoryUnavailableError as exc:
            raise ConversationStreamUnavailableError(503) from exc
        except PeerHTTPStatusError as exc:
            raise ConversationStreamUnavailableError(
                exc.status if exc.status in {403, 404, 409} else 503
            ) from exc
        except (OSError, ValueError) as exc:
            raise ConversationStreamUnavailableError(503) from exc

    async def _enter_at_home(
        self,
        stack: AsyncExitStack,
        exchange: AgentMessagePeerExchange,
        agent: UUID,
        body: bytes,
        hint: str | None,
    ) -> tuple[str, httpx.Response]:
        """The stream of the Host that runs `agent`, held by `stack`: the hinted one first."""
        if hint is not None and hint in self.relay.peer_nodes - {self.host}:
            try:
                response = await stack.enter_async_context(
                    await exchange.stream_peer(hint, _PATH, body)
                )
            except PeerHTTPStatusError as exc:
                if exc.status not in {404, 409}:
                    raise
            else:
                return hint, response
        directory = self.relay.directory
        located = None if directory is None else await directory.locate(agent)
        if located is None:
            raise ConversationStreamUnavailableError(404)
        response = await stack.enter_async_context(
            await exchange.stream_peer(located.node, _PATH, body)
        )
        return located.node, response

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
                    self.local.open_local(
                        request.agent, after_rev=request.after_rev, watch=request.watch
                    )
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
        return StreamPeerRoute(_PATH, self.receive, _REQUEST_LIMIT)
