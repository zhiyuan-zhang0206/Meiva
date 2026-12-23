# meiva:note
# Browser origins as values. Stdlib only, so it is safe to import at module load.
from __future__ import annotations

import ipaddress
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

__all__ = [
    "browser_origin_of",
    "local_browser_origins",
    "local_request_origin",
    "parse_node_browser_origin",
]

_DEFAULT_PORTS = {"http": 80, "https": 443}


# meiva:note
# `scheme://host[:port]` for the parts of a URL: host lowercased by `urlsplit`, an IPv6 literal
# bracketed again, the scheme's default port left out — the form a browser serializes.
def _origin(scheme: str, host: str, port: int | None) -> str:
    bracketed = f"[{host}]" if ":" in host else host
    suffix = "" if port is None or port == _DEFAULT_PORTS.get(scheme) else f":{port}"
    return f"{scheme}://{bracketed}{suffix}"


# meiva:note
# The canonical origin of an absolute URL, or None when it names no scheme or host.
def browser_origin_of(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return None
    return _origin(parts.scheme, parts.hostname, port)


# meiva:note
# The origins a browser on this machine shows for a plain HTTP listener on `port`.
def local_browser_origins(port: int) -> tuple[str, ...]:
    return tuple(_origin("http", host, port) for host in ("127.0.0.1", "localhost", "::1"))


# meiva:note
# The headers that say where a request was addressed or who forwarded it, keyed in lower case.
# None when one of them is given twice.
def _addressing_headers(headers: Iterable[tuple[str, str]]) -> dict[str, str] | None:
    said: dict[str, str] = {}
    for name, value in headers:
        key = name.lower()
        if key not in ("host", "forwarded", "x-real-ip") and not key.startswith("x-forwarded-"):
            continue
        if key in said:
            return None
        said[key] = value
    return said


# meiva:note
# Whether every forwarding header still present describes a sender and a listener on this
# computer. A header this function does not know makes the answer no.
def _forwarding_is_local(forwarding: dict[str, str], ports: set[str]) -> bool:
    accepted: dict[str, Callable[[str], bool]] = {
        "x-forwarded-proto": lambda value: value == "http",
        "x-forwarded-port": lambda value: value in ports,
        "x-forwarded-for": _is_loopback,
        "x-real-ip": _is_loopback,
    }
    return all(name in accepted and accepted[name](value) for name, value in forwarding.items())


# meiva:note
# Whether a request was sent to an address of this computer, decided from the request alone: the
# peer address says nothing, because a front proxy or a tunnel on this computer connects from
# loopback too. `origins` are the listener's configured browser origins; the plain HTTP ones are
# loopback by construction and name the ports that are ours. The answer is the origin the browser
# addressed, or None for anything else, including what cannot be read for certain: a TLS
# connection, a header given twice or with a list, an empty value, another address or port, or a
# forwarding header this function does not know.
def local_request_origin(
    scheme: str, headers: Iterable[tuple[str, str]], origins: Iterable[str]
) -> str | None:
    addresses = {urlsplit(o).netloc: o for o in origins if o.startswith("http://")}
    said = _addressing_headers(headers)
    if scheme != "http" or said is None:
        return None
    host = said.pop("host", None)
    # The web server's rewrite replaces `Host` with this listener's and names the original here.
    addressed = said.pop("x-forwarded-host", host)
    ports = {str(urlsplit(o).port or _DEFAULT_PORTS["http"]) for o in addresses.values()}
    if host not in addresses or addressed not in addresses:
        return None
    return addresses[addressed] if _forwarding_is_local(said, ports) else None


# meiva:note
# One Agent Host browser origin: a canonical HTTPS origin or a loopback HTTP origin, the two
# forms the host browser listener accepts (`meiva_meta_harness.browser_http.session`).
# Returns the origin and whether it is secure (HTTPS).
def parse_node_browser_origin(value: str) -> tuple[str, bool]:
    parsed = urlsplit(value)
    host = parsed.hostname
    if host is None or parsed.username is not None or parsed.password is not None:
        raise ValueError("Node browser origins require a hostname without user information")
    secure = parsed.scheme == "https"
    if not secure and (parsed.scheme != "http" or not _is_loopback(host)):
        raise ValueError("Node browser origins require HTTPS except for loopback")
    port = parsed.port
    host = f"[{host}]" if ":" in host else host
    default = 443 if secure else 80
    authority = host if port in (None, default) else f"{host}:{port}"
    if value != f"{parsed.scheme}://{authority}" or any(ch.isspace() for ch in value):
        raise ValueError("Node browser origins must be canonical origins without a path")
    return value, secure


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
