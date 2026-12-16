"""The Redis transport: client classes with the cluster's resilience settings, ACL-transition
auth retry, and the best-effort publish discipline.

Nothing here reads the settings: a caller names the URL (`open_async_redis`, `open_sync_redis`)
or goes through `EventBus` (`base.events.live.bus`), which holds the cluster URL and events
channel and hands out one shared async client per event loop. `aredis.Redis` binds its
connections to the running loop at first use, so the shared client is per loop; callers must
not `aclose()` it.
"""

from __future__ import annotations

import asyncio
import inspect
import socket
from collections.abc import Awaitable, Callable, Mapping
from typing import TypedDict, TypeGuard

import redis as _redis_sync
import redis.asyncio as aredis
from redis.exceptions import AuthenticationError, NoPermissionError, ResponseError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from base.events.live.redis_resilience import (
    HEALTH_CHECK_INTERVAL_S,
    SOCKET_CONNECT_TIMEOUT_S,
    WARN_THROTTLE_S,
    AuthRetry,
    keepalive_options,
    should_warn_publish_failure,
)
from base.host.boundary.untyped import object_of
from base.host.net.predicates import is_ipv4_literal
from base.log import logger

# weak-network resilience (F2):
# The central Postgres/Redis sit behind a TLS-MITM corp link; a half-dead
# connection must surface in tens of seconds, not the OS default TCP timeout
# (minutes) that once hung exec output streaming on a Redis hiccup. Mirrors the
# self-heal the agent db_pool already gets from psycopg check_connection on PG.
# Values live in base/events/live/redis_resilience.py — the single source both this
# module and redis_listener import (audit 2026-08-08 P2).


# socket_timeout must be None EXPLICITLY: since redis-py 5 the constructor
# default is 5s (DEFAULT_SOCKET_TIMEOUT), and a blanket 5s read timeout
# periodically cuts pubsub.listen()'s long blocking read (the hosted
# agent-host dispatcher reconnect-looped every 5s of idle — 2026-08-30 soak
# startup). Keepalive + health_check detect dead links without that side effect.
# meiva:note
# The keyword arguments redis-py's `from_url` / `Redis` take for connection resilience, by name, so
# a splat of them is checked against what this module meant to pass.
class RedisResilience(TypedDict):
    socket_timeout: float | None
    socket_keepalive: bool
    socket_keepalive_options: dict[int, int]
    socket_connect_timeout: float
    health_check_interval: float


RESILIENCE_KWARGS: RedisResilience = {
    "socket_timeout": None,
    "socket_keepalive": True,
    "socket_keepalive_options": keepalive_options(),
    "socket_connect_timeout": SOCKET_CONNECT_TIMEOUT_S,
    "health_check_interval": HEALTH_CHECK_INTERVAL_S,
}


def _is_keepalive_options(value: object) -> TypeGuard[Mapping[int, int]]:
    return isinstance(value, Mapping)


class PinnedIPv4Connection(_redis_sync.Connection):
    """`redis.Connection` whose `_connect` bypasses `getaddrinfo` for an
    IPv4-literal host, connecting directly over `AF_INET`.

    `redis.asyncio.Connection._connect` goes through `asyncio.open_connection`
    (stdlib asyncio's own `BaseEventLoop._ensure_resolved` already checks
    `ipaddress.ip_address(host)` and skips `getaddrinfo` for a literal — 0
    `getaddrinfo` calls, confirmed empirically), so it needs no fix. This
    sync `Connection._connect` calls `socket.getaddrinfo` unconditionally —
    no such check — so on a DNS64/NAT64 network it can receive a synthesized
    AAAA for a literal host (`base.host.net.predicates.is_ipv4_literal`), the same
    failure mode `base/host/net/http_dial.py` fixes for httpx's sync transport.
    """

    def _connect(self) -> socket.socket:
        if not is_ipv4_literal(self.host):
            return super()._connect()
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.socket_keepalive:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                if _is_keepalive_options(self.socket_keepalive_options):
                    for k, v in self.socket_keepalive_options.items():
                        sock.setsockopt(socket.IPPROTO_TCP, k, v)
            sock.settimeout(self.socket_connect_timeout)
            sock.connect((self.host, self.port))
            sock.settimeout(self.socket_timeout)
        except OSError:
            sock.close()
            raise
        return sock


class TransportAwareAsyncConnection(aredis.Connection):
    """`aredis.Connection` whose `is_connected` also sees a dead asyncio transport.

    redis-py's own `is_connected` only checks that `_reader` / `_writer` are
    non-None. When the peer / network kills the socket (outage, private-network blip),
    asyncio fires `connection_lost` on the transport — which nulls
    `_SelectorSocketTransport._write_ready` — but the redis Connection object
    is never told: `_writer` still references the dead transport, so
    `is_connected` stays True and `send_packed_command` skips reconnect, then
    `writelines` -> `_write_ready()` raises
    `TypeError: 'NoneType' object is not callable`. That is not an OSError /
    TimeoutError, so redis-py's except chain does not catch it; on the pubsub
    health-check path (parse_response -> check_health -> PING) it escaped all
    the way up and killed an agent process (an agent on a runner,
    2026-08-04, claim node crashed after a 45-minute network outage).

    Treating a transport that `is_closing()` (connection_lost already fired,
    or the transport was explicitly closed) as disconnected makes
    `send_packed_command` take redis-py's own reconnect path
    (`connect_check_health`), so the TypeError never happens. The half-open
    window before asyncio notices the death is still covered by redis-py's
    OSError / TimeoutError handling (keepalive bounds it in tens of seconds).
    """

    @property
    def is_connected(self) -> bool:
        if not super().is_connected:
            return False
        # `_writer` is an asyncio.StreamWriter; its `.transport` is None only
        # once the writer itself was closed, and `transport.is_closing()` is
        # True exactly when connection_lost fired (or close() was called) —
        # either way the socket can no longer carry writes.
        transport = object_of(getattr, self._writer, "transport", None)
        return not (isinstance(transport, asyncio.BaseTransport) and transport.is_closing())


# meiva:note
# Redis accepts TCP connections before the per-cluster ACL user is re-affirmed
# after a fresh start. Retrying auth failures through the normal redis-py retry
# path does not work: that retry intentionally only covers transport failures.
# Keep retries bounded so a bad ACL cannot pin a gateway request or an agent
# publisher forever; each wait is jittered (half the exponential cap plus a drawn share of
# the other half) so a fleet of restarted processes does not strike Redis again on the
# same exponential schedule.
_AUTH_RETRY_ERRORS = (AuthenticationError, NoPermissionError)


async def retry_auth_failures_async[T](
    operation: Callable[[], Awaitable[T]],
    *,
    attempt_timeout_s: float | None = None,
    auth_retry: AuthRetry,
) -> T:
    """Run an async Redis operation with bounded retry for ACL transition errors.

    Only AuthenticationError and NoPermissionError retry. Connection failures
    intentionally retain their existing caller-specific best-effort behavior.
    A caller that already has a per-operation timeout can keep it on each
    attempt while allowing the whole auth-transition sequence to use its
    bounded retry window. Callers composing commands own this one retry loop
    and explicitly disable command-level retries on those commands.
    """
    failure_count = 0
    waited_s = 0.0
    started_at = auth_retry.timers.monotonic()
    while True:
        try:
            if attempt_timeout_s is None:
                return await operation()
            return await asyncio.wait_for(operation(), timeout=attempt_timeout_s)
        except _AUTH_RETRY_ERRORS:
            failure_count += 1
            if failure_count >= auth_retry.policy.max_attempts:
                raise
            delay_s = auth_retry.next_delay(
                failure_count=failure_count,
                waited_s=waited_s,
                elapsed_s=auth_retry.timers.monotonic() - started_at,
            )
            if delay_s <= 0:
                raise
            await auth_retry.timers.asleep(delay_s)
            waited_s += delay_s


def retry_auth_failures_sync[T](operation: Callable[[], T], *, auth_retry: AuthRetry) -> T:
    """Synchronous counterpart of retry_auth_failures_async."""
    failure_count = 0
    waited_s = 0.0
    started_at = auth_retry.timers.monotonic()
    while True:
        try:
            return operation()
        except _AUTH_RETRY_ERRORS:
            failure_count += 1
            if failure_count >= auth_retry.policy.max_attempts:
                raise
            delay_s = auth_retry.next_delay(
                failure_count=failure_count,
                waited_s=waited_s,
                elapsed_s=auth_retry.timers.monotonic() - started_at,
            )
            if delay_s <= 0:
                raise
            auth_retry.timers.sleep(delay_s)
            waited_s += delay_s


# meiva:note
# redis-py's `execute_command` is typed with unknown parameters, so the retry wrapper reaches the base
# class's method by name and calls it through `object`: `_base_execute` returns the unbound method of
# `owner`, which the wrapper then calls with `self` and its own arguments unchanged.
def _base_execute(owner: type) -> Callable[..., object]:
    execute = object_of(getattr, owner, "execute_command")
    if not callable(execute):
        raise TypeError(f"{owner.__name__}.execute_command is not callable")
    return execute


async def _awaited(pending: Awaitable[object]) -> object:
    return await pending


class AuthRetryAsyncRedis(aredis.Redis):
    """Redis client whose ordinary async commands survive ACL re-affirmation."""

    _auth_retry: AuthRetry

    async def execute_command(
        self, *args: object, auth_retry: bool = True, **options: object
    ) -> object:
        async def _execute() -> object:
            pending = _base_execute(aredis.Redis)(self, *args, **options)
            if not inspect.isawaitable(pending):
                raise TypeError("redis-py async execute_command did not answer an awaitable")
            return await _awaited(pending)

        return (
            await retry_auth_failures_async(_execute, auth_retry=self._auth_retry)
            if auth_retry
            else await _execute()
        )


class AuthRetrySyncRedis(_redis_sync.Redis):
    """Redis client whose ordinary synchronous commands survive ACL re-affirmation."""

    _auth_retry: AuthRetry

    def execute_command(self, *args: object, auth_retry: bool = True, **options: object) -> object:
        def _execute() -> object:
            return _base_execute(_redis_sync.Redis)(self, *args, **options)

        return (
            retry_auth_failures_sync(_execute, auth_retry=self._auth_retry)
            if auth_retry
            else _execute()
        )


def open_async_redis(
    redis_url: str,
    *,
    decode_responses: bool = True,
    auth_retry: AuthRetry,
) -> AuthRetryAsyncRedis:
    """Open an async Redis client for a caller-owned connection lifecycle.

    Pub/sub subscribers use this rather than the per-loop shared publisher
    client because they own a socket per subscription, while ordinary commands
    still receive the same ACL-transition retry policy.
    """
    client = AuthRetryAsyncRedis.from_url(  # pyright: ignore[reportUnknownMemberType] — redis-py types from_url's **kwargs as Unknown; the call is fully typed.
        redis_url,
        decode_responses=decode_responses,
        connection_class=TransportAwareAsyncConnection,
        **RESILIENCE_KWARGS,
    )
    if not isinstance(client, AuthRetryAsyncRedis):
        raise TypeError(f"from_url answered {type(client).__name__}, not AuthRetryAsyncRedis")
    client._auth_retry = auth_retry
    return client


# Rate-limit the NOPERM WARNING per (channel, error-type): a persistent ACL
# outage funnels every event through here, so warning on each one would flood the
# log. First occurrence — and then at most once per `_WARN_THROTTLE_S` — logs
# WARNING; suppressed repeats drop to DEBUG so the signal stays visible without
# spamming. Keyed per channel so a genuinely new mis-scoped channel still surfaces.
_WARN_THROTTLE_S = WARN_THROTTLE_S


def _log_publish_failure(
    exc: BaseException,
    *,
    channel: str,
    context: str,
    warn_last: dict[tuple[str, str], float],
    now: float,
) -> None:
    """Log a known Redis/network publish failure after bounded recovery.

    ACL rejection warns with per-bus throttling; transport failures log at DEBUG.
    Unknown exceptions propagate from the publisher to its calling owner.
    """
    tag = f" [{context}]" if context else ""
    if isinstance(exc, ResponseError):
        if should_warn_publish_failure(
            warn_last,
            channel=channel,
            error_type=type(exc).__name__,
            now=now,
            throttle_s=_WARN_THROTTLE_S,
        ):
            logger.warning(
                "publish to {ch!r} rejected by redis ({exc!r}){tag} — the cluster "
                "redis ACL user lacks this channel; the live event is dropped "
                "(best-effort). Check the cluster redis ACL grants.",
                ch=channel,
                exc=exc,
                tag=tag,
            )
        else:
            logger.debug(
                "publish to {ch!r} still rejected by redis ({exc!r}){tag} — "
                "rate-limited (already warned within {w:.0f}s).",
                ch=channel,
                exc=exc,
                tag=tag,
                w=_WARN_THROTTLE_S,
            )
    elif isinstance(exc, (RedisConnectionError, RedisTimeoutError, OSError, TimeoutError)):
        logger.debug(
            "publish to {ch!r} skipped ({exc!r}){tag} — best-effort; pub/sub is a "
            "latency optimization and the durable DB write is unaffected.",
            ch=channel,
            exc=exc,
            tag=tag,
        )


async def publish_via(
    client: Callable[[], AuthRetryAsyncRedis],
    channel: str,
    payload: str,
    *,
    warn_last: dict[tuple[str, str], float],
    attempt_timeout_s: float,
    context: str = "",
    auth_retry: AuthRetry,
) -> int | None:
    """Publish on the caller-owned client, recovering only known Redis/network errors.

    Client construction is inside the same bounded failure policy as publish.
    Programming errors in either step propagate to the caller.

    A normal command must not inherit the pub/sub listener's unbounded read: the shared client
    deliberately pins ``socket_timeout=None`` because listeners use the same connection class and
    legitimately block while idle, so a command caller that is only a latency optimization gets its
    own operation-level bound, `attempt_timeout_s`.
    """
    try:

        async def _publish() -> int:
            # redis-py types publish()'s **kwargs as Unknown; the call itself is fully typed.
            return await client().publish(  # pyright: ignore[reportUnknownMemberType]
                channel, payload, auth_retry=False
            )

        return await retry_auth_failures_async(
            _publish,
            attempt_timeout_s=attempt_timeout_s,
            auth_retry=auth_retry,
        )
    except (ResponseError, RedisConnectionError, RedisTimeoutError, OSError, TimeoutError) as exc:
        _log_publish_failure(
            exc,
            channel=channel,
            context=context,
            warn_last=warn_last,
            now=auth_retry.timers.monotonic(),
        )
        return None


def publish_sync_via(
    open_client: Callable[[], AuthRetrySyncRedis],
    channel: str,
    payload: str,
    *,
    warn_last: dict[tuple[str, str], float],
    context: str = "",
    auth_retry: AuthRetry,
) -> int | None:
    """`publish_best_effort_sync` on a one-off client from `open_client()`; shared by the handle
    (`EventBus.publish_best_effort_sync`) and the module-level shim."""
    try:
        client = open_client()
        try:

            def _publish() -> int:
                # redis-py types publish()'s **kwargs as Unknown; the call itself is fully typed.
                return client.publish(channel, payload, auth_retry=False)  # pyright: ignore[reportUnknownMemberType]

            return retry_auth_failures_sync(_publish, auth_retry=auth_retry)
        finally:
            client.close()
    except (ResponseError, RedisConnectionError, RedisTimeoutError, OSError, TimeoutError) as exc:
        _log_publish_failure(
            exc,
            channel=channel,
            context=context,
            warn_last=warn_last,
            now=auth_retry.timers.monotonic(),
        )
        return None


def open_sync_redis(
    redis_url: str,
    *,
    decode_responses: bool = False,
    auth_retry: AuthRetry,
) -> AuthRetrySyncRedis:
    """A new synchronous client on `redis_url` with the cluster's resilience settings."""
    client = AuthRetrySyncRedis.from_url(  # pyright: ignore[reportUnknownMemberType] — redis-py types from_url's **kwargs as Unknown; the call is fully typed.
        redis_url,
        decode_responses=decode_responses,
        connection_class=PinnedIPv4Connection,
        **RESILIENCE_KWARGS,
    )
    if not isinstance(client, AuthRetrySyncRedis):
        raise TypeError(f"from_url answered {type(client).__name__}, not AuthRetrySyncRedis")
    client._auth_retry = auth_retry
    return client
