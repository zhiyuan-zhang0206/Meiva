"""Where a webhook may be sent: the check of a callback URL, and the connection it allows."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from urllib.parse import urlparse

import httpx

_TIMEOUT_S = 10.0
_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


async def _start_of(reply: httpx.Response, limit: int) -> bytes:
    # A reply that is packed although `identity` was asked for is not unpacked: a few KiB of it can
    # hold gigabytes.
    if limit == 0 or reply.headers.get("content-encoding", "identity") != "identity":
        return b""
    return await anext(reply.aiter_bytes(limit), b"")


class UnresolvedWebhookHostError(ValueError):
    """The name server gave no address; it may give one later."""


@dataclass(frozen=True, slots=True)
class WebhookTarget:
    """A callback URL and the addresses its host was checked to have.

    `post` connects to those addresses and does not resolve the name again. The receiver still sees
    its own name: in `Host`, in the TLS handshake, and in the certificate it has to present.
    """

    url: str
    addresses: tuple[str, ...]

    async def post(
        self,
        client: httpx.AsyncClient,
        *,
        content: bytes,
        headers: Mapping[str, str],
        deadline_s: float,
        reply_limit: int = 0,
    ) -> httpx.Response:
        """The receiver's status, with at most the first `reply_limit` bytes of its body.

        `deadline_s` ends the whole exchange: the timeouts below start again with every byte.
        """
        named = httpx.URL(self.url)
        # The addresses share one connect budget, so a host with many dead ones holds nobody up.
        timeout = httpx.Timeout(_TIMEOUT_S, connect=_TIMEOUT_S / len(self.addresses))

        async def send(address: str) -> httpx.Response:
            async with client.stream(
                "POST",
                named.copy_with(host=address),
                content=content,
                headers={
                    **headers,
                    "Host": named.netloc.decode("ascii"),
                    "Accept-Encoding": "identity",
                },
                extensions={"sni_hostname": named.raw_host.decode("ascii")},
                follow_redirects=False,
                timeout=timeout,
            ) as reply:
                body = await _start_of(reply, reply_limit)
                return httpx.Response(reply.status_code, content=body)

        *others, last = self.addresses
        try:
            async with asyncio.timeout(deadline_s):
                for address in others:
                    # Nothing was sent yet, so the next address can still be asked.
                    with suppress(httpx.ConnectError, httpx.ConnectTimeout):
                        return await send(address)
                return await send(last)
        except TimeoutError as exc:
            raise httpx.ReadTimeout("The webhook receiver did not finish its reply") from exc


def _is_disallowed_ip(raw_ip: str, *, allow_loopback: bool, allow_fake_ip: bool = False) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return not allow_loopback
    if allow_fake_ip and isinstance(addr, ipaddress.IPv4Address) and addr in _FAKE_IP_NET:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local:
        return True
    # Private, link-local, unspecified and carrier-grade NAT addresses are not global.
    return addr.is_multicast or addr.is_reserved or not addr.is_global


def _default_resolve_host(hostname: str) -> Sequence[str]:
    infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    results: list[str] = []
    for _family, _kind, _proto, _canon, sockaddr in infos:
        if sockaddr:
            host = sockaddr[0]
            if isinstance(host, str):
                results.append(host)
    return tuple(dict.fromkeys(results))


def _is_access(scheme: str, *, allow_loopback: bool, is_loopback_name: bool) -> bool:
    return scheme == "https" or (scheme == "http" and allow_loopback and is_loopback_name)


def _checked_url(url: str, *, allow_loopback: bool) -> tuple[str, str]:
    """`url` without surrounding space, and its host name, when its text alone allows a webhook."""
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    _ = parsed.port  # Raises ValueError when no connection can have it.
    scheme = parsed.scheme.casefold()
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("Webhook URL requires a host")
    is_loopback_name = hostname.casefold() in {"localhost", "127.0.0.1", "::1"}
    if not _is_access(scheme, allow_loopback=allow_loopback, is_loopback_name=is_loopback_name):
        raise ValueError("Webhook URL must use https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("Webhook URL must not embed credentials")
    if parsed.fragment:
        raise ValueError("Webhook URL must not contain a fragment")
    try:
        _ = httpx.URL(cleaned)
    except httpx.InvalidURL as exc:
        raise ValueError(f"Webhook URL is malformed: {exc}") from exc
    return cleaned, hostname


def resolve_webhook_target(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_fake_ip: bool = False,
    resolve_host: Callable[[str], Sequence[str]] | None = None,
) -> WebhookTarget:
    """Check `url` and every address its host has now; the target keeps those addresses."""
    cleaned, hostname = _checked_url(url, allow_loopback=allow_loopback)
    try:
        ip_literal = ipaddress.ip_address(hostname)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(str(ip_literal), allow_loopback=allow_loopback, allow_fake_ip=False):
            raise ValueError(f"Webhook IP address is forbidden: {hostname}")
        return WebhookTarget(cleaned, (str(ip_literal),))

    resolver = _default_resolve_host if resolve_host is None else resolve_host
    try:
        resolved = resolver(hostname)
    except OSError as exc:
        raise UnresolvedWebhookHostError(f"Unable to resolve webhook host {hostname!r}") from exc
    if not resolved:
        raise UnresolvedWebhookHostError(f"Webhook host resolved to no addresses: {hostname!r}")
    for candidate in resolved:
        if _is_disallowed_ip(candidate, allow_loopback=allow_loopback, allow_fake_ip=allow_fake_ip):
            raise ValueError(f"Webhook host {hostname!r} resolved to forbidden IP {candidate}")
    return WebhookTarget(cleaned, tuple(resolved))


def validate_webhook_url(
    url: str,
    *,
    allow_loopback: bool = False,
    allow_fake_ip: bool = False,
    resolve_host: Callable[[str], Sequence[str]] | None = None,
) -> str:
    return resolve_webhook_target(
        url,
        allow_loopback=allow_loopback,
        allow_fake_ip=allow_fake_ip,
        resolve_host=resolve_host,
    ).url
