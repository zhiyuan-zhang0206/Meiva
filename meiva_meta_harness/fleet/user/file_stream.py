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
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.domain.to_user.file_stream import (
    SITE_ENTRY_HEADER,
    SITE_ROOT_HEADER,
    FileStream,
    fixed_stream,
)
from meiva_meta_harness.domain.to_user.host_workspace import FileMediaQuery, HostFileMediaRead
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import find_owner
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
    SITE_ENTRY_HEADER,
    SITE_ROOT_HEADER,
    "Cross-Origin-Resource-Policy",
    "ETag",
    "X-Content-Type-Options",
)
# The asked Host does not run the Agent: it never did, or the Agent has left it.
_ELSEWHERE = frozenset({"agent_not_found", "file_placement_changed"})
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


async def _close(answer: tuple[AsyncExitStack, FileStream]) -> None:
    _ = await answer[0].__aexit__(None, None, None)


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
    async def open(
        self, address: UUID | int, query: FileMediaQuery, hint: str | None = None
    ) -> AsyncGenerator[FileStream]:
        async with AsyncExitStack() as stack:
            yield await self._open(stack, address, query, hint)

    async def _open(
        self,
        stack: AsyncExitStack,
        address: UUID | int,
        query: FileMediaQuery,
        hint: str | None,
    ) -> FileStream:
        try:
            agent = await self.resolve_alias(address) if isinstance(address, int) else address
            if agent is None:
                return fixed_stream(*file_error(404, "agent_not_found"))
            request = HostFileMediaRead.model_validate({**query.model_dump(), "agent": agent})
            if self.relay is None:
                return await stack.enter_async_context(self.local.open(request))
            return await self._open_at_home(stack, self.relay, request, hint)
        except NotCurrentHostError:
            return fixed_stream(*file_error(409, "file_placement_changed"))
        except PeerHTTPStatusError as error:
            return _refusal(error)
        except (OSError, SQLiteError, ValueError) as error:
            return fixed_stream(*file_peer_failure(error))

    async def _open_at_home(
        self, stack: AsyncExitStack, relay: UserRelay, request: HostFileMediaRead, hint: str | None
    ) -> FileStream:
        left = False
        if relay.local.hosted_here(request.agent):
            try:
                return await stack.enter_async_context(self.local.open(request))
            except NotCurrentHostError:
                left = True
        stream, moved = None, False
        if hint is not None and hint in relay.peer_nodes - {self.local.writes.node.local_node}:
            stream, moved = await self._ask_hinted(stack, relay, hint, request)
        if stream is None:
            stream, elsewhere = await self._ask_peers(stack, relay, request)
            moved = moved or elsewhere
        if stream is not None:
            return stream
        # It may have moved here while the peers were asked.
        if not left and relay.local.hosted_here(request.agent):
            return await stack.enter_async_context(self.local.open(request))
        if left or moved:
            return fixed_stream(*file_error(409, "file_placement_changed"))
        return fixed_stream(*file_error(404, "agent_not_found"))

    async def _ask_hinted(
        self, stack: AsyncExitStack, relay: UserRelay, host: str, request: HostFileMediaRead
    ) -> tuple[FileStream | None, bool]:
        """Ask the Host the caller's list has the Agent on. No stream when it does not run it,
        with whether it says the Agent left."""
        if relay.exchange is None:
            return None, False
        try:
            held, stream = await self._ask_held(relay.exchange, host, request)
        except PeerHTTPStatusError as error:
            reason = _reason(error)
            if reason not in _ELSEWHERE:
                raise
            return None, reason == "file_placement_changed"
        _ = await stack.enter_async_context(held)
        return stream, False

    async def _ask_peers(
        self, stack: AsyncExitStack, relay: UserRelay, request: HostFileMediaRead
    ) -> tuple[FileStream | None, bool]:
        """Ask every peer for the file itself; the one that runs the Agent answers with it.

        Returns that stream, or none with whether a peer said the Agent had left it. For reads
        only: the first such answer wins, so two Hosts claiming one Agent go unnoticed. A peer
        that gives no answer matters only when no other one has the file, and then
        `DirectoryUnavailableError` is raised: the Agent may be there, so it is not called missing.
        """
        exchange = relay.exchange
        if exchange is None:
            return None, False
        moved = False

        async def claim(host: str) -> tuple[AsyncExitStack, FileStream] | None:
            nonlocal moved
            try:
                return await self._ask_held(exchange, host, request)
            except PeerHTTPStatusError as error:
                reason = _reason(error)
                if reason is None:
                    raise
                if reason not in _ELSEWHERE:
                    # The home Host's own refusal of the file is its answer.
                    return AsyncExitStack(), _refusal(error)
                moved = moved or reason == "file_placement_changed"
                return None

        hosts = relay.peer_nodes - {self.local.writes.node.local_node}
        found = await find_owner(hosts, claim, discard=_close)
        if found is None:
            return None, moved
        held, stream = found
        _ = await stack.enter_async_context(held)
        return stream, moved

    async def _ask_held(
        self, exchange: AgentMessagePeerExchange, node: str, request: HostFileMediaRead
    ) -> tuple[AsyncExitStack, FileStream]:
        """One peer's stream with what keeps it open, for the caller to hold or close."""
        async with AsyncExitStack() as stack:
            stream = await self._ask(stack, exchange, node, request)
            return stack.pop_all(), stream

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
