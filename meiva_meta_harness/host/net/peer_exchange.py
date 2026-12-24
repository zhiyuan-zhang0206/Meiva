from __future__ import annotations

import asyncio
import ssl
from collections.abc import AsyncGenerator, AsyncIterator, Generator
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from functools import cached_property
from typing import Annotated, Final

import httpx
from httpx import USE_CLIENT_DEFAULT
from pydantic import BaseModel, ConfigDict, Field

HOST_QUIESCE_PATH: Final[str] = "/host-local/quiesce"
# Claiming and copying fleet aliases between hosts (peer listener).
FLEET_ALIASES_PEER_PATH: Final[str] = "/host-local/fleet-aliases"


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class PeerErrorReply(_Wire):
    """The error body every host-local peer route returns on a refusal."""

    error: Annotated[str, Field(min_length=1)]


class HostQuiesceRequest(_Wire):
    timeout_s: Annotated[float, Field(ge=0, allow_inf_nan=False)] = 0.0
    status_only: bool = False


class HostQuiesceReply(_Wire):
    ok: bool
    quiescing: bool
    drained: bool
    running_turns: Annotated[int, Field(ge=0)]
    ready_at: str | None = None
    quiesce_started_at: str | None = None


# How long to wait for a peer that checks a model against its harness catalogue before it answers.
# It reads the catalogue at most once a minute. The first read took up to 5.2 s on an idle machine
# (Antigravity), and the slowest login probe gives up after 18 s.
CATALOGUE_CHECK_TIMEOUT_S = 22.0


class PeerHTTPStatusError(ConnectionError):
    def __init__(self, status: int, body: bytes = b"", *, detail: str | None = None) -> None:
        super().__init__(
            f"Peer HTTP {status}" if detail is None else f"Peer HTTP {status}: {detail}"
        )
        self.status = status
        self.body = body

    @property
    def reason(self) -> str | None:
        """What the peer said about its refusal."""
        try:
            return PeerErrorReply.model_validate_json(self.body).error
        except ValueError:
            return None


class PeerUnreachableError(ConnectionError):
    """No connection to the peer was made, so it received nothing."""


class PeerTimeoutError(ConnectionError):
    """The peer was reached but did not answer in time."""


class PeerReplyTooLargeError(ValueError): ...


class PeerRefusedError(PeerHTTPStatusError):
    """The peer answered that it took nothing."""


class PeerUnconfirmedError(ConnectionError):
    """The request may have reached the peer and taken effect; `error` says what happened."""

    def __init__(self, error: Exception) -> None:
        super().__init__(str(error) or type(error).__name__)
        self.error = error


# The statuses with which a host-local route says it took nothing.
_REFUSALS = frozenset({400, 403, 404, 409, 413, 422, 503})


@contextmanager
def classified_send() -> Generator[None]:
    """Turn a failed send into one of three answers: not delivered (`PeerUnreachableError`),
    refused (`PeerRefusedError`) or unconfirmed (`PeerUnconfirmedError`). Nothing is sent again."""
    try:
        yield
    except PeerUnreachableError:
        raise
    except PeerHTTPStatusError as error:
        if error.status in _REFUSALS:
            raise PeerRefusedError(error.status, error.body) from error
        raise PeerUnconfirmedError(error) from error
    except (OSError, ValueError) as error:
        raise PeerUnconfirmedError(error) from error


def peer_headers(bearer_token: str | None) -> dict[str, str]:
    """The one header set every peer request carries; sender identity rides the body."""
    headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
    if bearer_token is not None:
        headers["Authorization"] = f"Bearer {bearer_token}"
    return headers


async def read_peer_error_body(response: httpx.Response, limit: int) -> bytes:
    raw = bytearray()
    async for part in response.aiter_bytes(chunk_size=65536):
        if len(raw) + len(part) > limit:
            break
        raw.extend(part)
    return bytes(raw)


class _OwnedBody(httpx.AsyncByteStream):
    def __init__(self, body: httpx.AsyncByteStream, owner: httpx.AsyncHTTPTransport) -> None:
        self._body = body
        self._owner = owner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for part in self._body:
            yield part

    async def aclose(self) -> None:
        try:
            await self._body.aclose()
        finally:
            await self._owner.aclose()


class _ConnectionPerRequest(httpx.AsyncBaseTransport):
    """Every request has its own connection, which closes with its response."""

    @cached_property
    def _tls(self) -> ssl.SSLContext:
        return httpx.create_ssl_context(trust_env=False)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        # A plaintext request has no certificate to load.
        verify = self._tls if request.url.scheme == "https" else False
        owner = httpx.AsyncHTTPTransport(verify=verify, trust_env=False)
        try:
            response = await owner.handle_async_request(request)
        except BaseException:
            await owner.aclose()
            raise
        if not isinstance(response.stream, httpx.AsyncByteStream):
            raise TypeError("an async transport answered with a blocking stream")
        response.stream = _OwnedBody(response.stream, owner)
        return response


# meiva:note
# No pool shared between requests: httpcore loses a pooled connection when a native `task.cancel()`
# lands in its cleanup (its anyio shield does not hold those off), and a full pool stalls every
# later request. Closing a request's own transport reaches the socket before it can suspend.
def peer_client(timeout_s: float) -> httpx.AsyncClient:
    """The client for requests to other Hosts."""
    return httpx.AsyncClient(timeout=timeout_s, transport=_ConnectionPerRequest(), trust_env=False)


async def post_peer_bytes(
    client: httpx.AsyncClient,
    url: httpx.URL,
    payload: bytes,
    *,
    limit: int,
    bearer_token: str | None = None,
    timeout_s: float | None = None,
) -> bytes:
    """`timeout_s` replaces the client's own timeout for a reply that is known to be slow."""
    raw = bytearray()
    try:
        async with client.stream(
            "POST",
            url,
            content=payload,
            headers=peer_headers(bearer_token),
            follow_redirects=False,
            timeout=USE_CLIENT_DEFAULT
            if timeout_s is None
            # Connecting gives up first, so a caller's deadline of `timeout_s` cannot turn
            # "no connection" into "maybe delivered".
            else httpx.Timeout(5, connect=min(5.0, 0.75 * timeout_s), read=timeout_s),
        ) as response:
            if response.status_code != 200:
                body = await read_peer_error_body(response, limit)
                raise PeerHTTPStatusError(response.status_code, body)
            async for part in response.aiter_bytes(chunk_size=65536):
                if len(raw) + len(part) > limit:
                    raise PeerReplyTooLargeError("peer reply exceeds the limit")
                raw.extend(part)
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise PeerUnreachableError(str(exc) or type(exc).__name__) from exc
    except httpx.TimeoutException as exc:
        raise PeerTimeoutError(str(exc) or type(exc).__name__) from exc
    except httpx.RequestError as exc:
        raise ConnectionError(str(exc) or type(exc).__name__) from exc
    return bytes(raw)


@asynccontextmanager
async def open_peer_stream(
    client: httpx.AsyncClient,
    url: httpx.URL,
    payload: bytes,
    bearer_token: str | None,
    *,
    statuses: frozenset[int] = frozenset({200}),
) -> AsyncGenerator[httpx.Response]:
    try:
        async with AsyncExitStack() as stack:
            async with asyncio.timeout(5):
                response = await stack.enter_async_context(
                    client.stream(
                        "POST",
                        url,
                        content=payload,
                        headers=peer_headers(bearer_token),
                        follow_redirects=False,
                        timeout=httpx.Timeout(5, read=25),
                    )
                )
                if response.status_code not in statuses:
                    body = await read_peer_error_body(response, 4096)
                    raise PeerHTTPStatusError(response.status_code, body)
            yield response
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise PeerUnreachableError(str(exc) or type(exc).__name__) from exc
    except httpx.TimeoutException as exc:
        raise PeerTimeoutError(str(exc) or type(exc).__name__) from exc
    except httpx.RequestError as exc:
        raise ConnectionError(str(exc) or type(exc).__name__) from exc
