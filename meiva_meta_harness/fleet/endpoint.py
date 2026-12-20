import asyncio
import socket
from ipaddress import ip_address

import httpx

from meiva_meta_harness.fleet.config import PeerConfig


def peer_endpoint(raw: str, peer: PeerConfig) -> httpx.URL:
    endpoint = httpx.URL(raw)
    if (
        endpoint.scheme not in {"http", "https"}
        or not endpoint.host
        or endpoint.path != "/"
        or endpoint.userinfo
        or endpoint.query
        or endpoint.fragment
    ):
        raise ValueError("peer endpoint must be an absolute base HTTP(S) URL")
    if endpoint.scheme == "http":
        try:
            address = ip_address(endpoint.host)
        except ValueError:
            if endpoint.host != "localhost" and peer.protected_peer_network is None:
                raise ValueError("Plaintext peer DNS requires a protected peer network") from None
        else:
            if not peer.admits_plaintext(address):
                raise ValueError("Plaintext peer endpoint is outside the protected peer network")
    return endpoint


async def resolve_peer_endpoint(peer: PeerConfig, endpoint: httpx.URL) -> httpx.URL:
    if endpoint.scheme == "https":
        return endpoint
    if endpoint.host == "localhost":
        return endpoint.copy_with(host="127.0.0.1")
    loop = asyncio.get_running_loop()
    try:
        results = await loop.getaddrinfo(
            endpoint.host, endpoint.port or 80, type=socket.SOCK_STREAM
        )
    except socket.gaierror as exc:
        raise ConnectionError("Plaintext peer endpoint cannot be resolved") from exc
    for _, _, _, _, address_info in results:
        address = ip_address(address_info[0])
        if peer.admits_plaintext(address):
            return endpoint.copy_with(host=str(address))
    raise ConnectionError(
        "Plaintext peer endpoint has no address inside the protected peer network"
    )
