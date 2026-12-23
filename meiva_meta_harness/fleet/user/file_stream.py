"""Send an Agent's file to the browser, from this Host or from the Host that runs the Agent."""

from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from sqlite3 import Error as SQLiteError
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, ValidationError

from base.daemon.http_transport import IteratorBody, RouteAnswer
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileStreams,
    file_error,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_directory import (
    AmbiguousAgentAliasError,
)
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.to_user.file_stream import (
    FileStream,
    fixed_stream,
)
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery, HostFileMediaRead
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.listener import StreamPeerRoute
from meiva_meta_harness.fleet.user.user_relay import UserRelay, file_peer_failure
from meiva_meta_harness.fleet.user.user_wire import MAX_USER_REQUEST
from meiva_meta_harness.host.net.peer_exchange import PeerHTTPStatusError

_PATH = "/host-local/user-peer-file"
_RESPONDER = "X-Meiva-Stream-Host"
_LENGTH = "X-Meiva-File-Length"
_STATUSES = frozenset({200, 206, 304, 416})
_FORWARDED = (
    "Accept-Ranges",
    "Cache-Control",
    "Content-Disposition",
    "Content-Range",
    "Cross-Origin-Resource-Policy",
    "ETag",
    "X-Content-Type-Options",
)
# The Host that was asked does not run the Agent, though it said so a moment before.
_MOVED = frozenset({"file_placement_changed", "not_home"})
# A paused video keeps its connection open without reading.
_PAUSED_S = 3600.0


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ingress: str
    read: HostFileMediaRead


class _Reason(BaseModel):
    code: str


async def _body(response: httpx.Response) -> AsyncIterator[bytes]:
    try:
        async for part in response.aiter_bytes():
            yield part
    except httpx.HTTPError as error:
        raise ConnectionError(f"peer file stream ended: {type(error).__name__}") from error


def _reason(error: PeerHTTPStatusError) -> str | None:
    try:
        return _Reason.model_validate_json(error.body).code
    except ValidationError:
        return None


def _refusal(error: PeerHTTPStatusError) -> FileStream:
    """The reason the peer gave; a reply without one is a failure of the peer itself."""
    code = _reason(error)
    if code is None:
        return fixed_stream(*file_peer_failure(error))
    return fixed_stream(*file_error(error.status, code))


@dataclass(frozen=True, slots=True)
class FileEndpoint:
    local: LocalFileStreams
    resolve_alias: Callable[[int], Awaitable[UUID | None]]
    # None on a Host that has no peers.
    relay: UserRelay | None = None

    @asynccontextmanager
    async def open(self, address: UUID | int, query: FileMediaQuery) -> AsyncGenerator[FileStream]:
        async with AsyncExitStack() as stack:
            yield await self._open(stack, address, query)

    async def _open(
        self, stack: AsyncExitStack, address: UUID | int, query: FileMediaQuery
    ) -> FileStream:
        try:
            agent = await self.resolve_alias(address) if isinstance(address, int) else address
            if agent is None:
                return fixed_stream(*file_error(404, "agent_not_found"))
            request = HostFileMediaRead.model_validate({**query.model_dump(), "agent": agent})
            if self.relay is None:
                return await stack.enter_async_context(self.local.open(request))
            return await self._open_at_home(stack, self.relay, request)
        except AmbiguousAgentAliasError:
            return fixed_stream(*file_error(409, "agent_ambiguous"))
        except NotCurrentHostError:
            return fixed_stream(*file_error(409, "file_placement_changed"))
        except PeerHTTPStatusError as error:
            return _refusal(error)
        except (OSError, SQLiteError, ValueError) as error:
            return fixed_stream(*file_peer_failure(error))

    async def _open_at_home(
        self, stack: AsyncExitStack, relay: UserRelay, request: HostFileMediaRead
    ) -> FileStream:
        home = await self._home(relay, request.agent)
        if home is None:
            return fixed_stream(*file_error(404, "agent_not_found"))
        try:
            return await self._open_at(stack, relay, home, request)
        except (NotCurrentHostError, PeerHTTPStatusError) as error:
            if isinstance(error, PeerHTTPStatusError) and _reason(error) not in _MOVED:
                raise
            # That Host may still be the first to claim the Agent, so ask only the others.
            home = await self._home(relay, request.agent, besides=home)
            if home is None:
                raise
        return await self._open_at(stack, relay, home, request)

    async def _home(
        self, relay: UserRelay, agent: UUID, *, besides: str | None = None
    ) -> str | None:
        here = self.local.writes.node.local_node
        if besides != here and relay.local.hosted_here(agent):
            return here
        if relay.directory is None:
            return None
        home = await relay.directory.locate_for_read(agent, besides=besides)
        return None if home is None else home.node

    async def _open_at(
        self, stack: AsyncExitStack, relay: UserRelay, home: str, request: HostFileMediaRead
    ) -> FileStream:
        if home == self.local.writes.node.local_node:
            return await stack.enter_async_context(self.local.open(request))
        if relay.exchange is None:
            return fixed_stream(*file_error(404, "agent_not_found"))
        return await self._ask(stack, relay.exchange, home, request)

    async def _ask(
        self,
        stack: AsyncExitStack,
        exchange: AgentMessagePeerExchange,
        home: str,
        request: HostFileMediaRead,
    ) -> FileStream:
        body = _Request(ingress=self.local.writes.node.local_node, read=request)
        response = await stack.enter_async_context(
            await exchange.stream_peer(
                home, _PATH, body.model_dump_json().encode(), statuses=_STATUSES
            )
        )
        if response.headers.get(_RESPONDER) != home:
            raise ConnectionError("another Host answered the file request")
        return FileStream(
            response.status_code,
            response.headers["content-type"],
            int(response.headers[_LENGTH]),
            _body(response),
            {name: response.headers[name] for name in _FORWARDED if name in response.headers},
        )

    async def receive(self, body: bytes) -> RouteAnswer:
        try:
            request = _Request.model_validate_json(body)
        except ValidationError:
            return 400, b'{"error":"invalid file request"}', "application/json"
        node = self.local.writes.node.local_node
        if request.ingress == node or not self.local.writes.is_known_host(request.ingress):
            return 403, b'{"error":"unknown file ingress"}', "application/json"
        async with AsyncExitStack() as stack:
            try:
                stream = await stack.enter_async_context(self.local.open(request.read))
            except NotCurrentHostError:
                return file_error(409, "file_placement_changed")
            headers = {**stream.headers, _RESPONDER: node, _LENGTH: str(stream.length)}
            held = stack.pop_all()
        return (
            stream.status,
            IteratorBody(stream.chunks, held.aclose, _PAUSED_S),
            stream.content_type,
            headers,
        )

    def route(self) -> StreamPeerRoute:
        return StreamPeerRoute(_PATH, self.receive, MAX_USER_REQUEST)
