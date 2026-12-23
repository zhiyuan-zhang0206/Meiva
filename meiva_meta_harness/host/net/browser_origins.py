# meiva:note
# Browser origins as values. Stdlib only, so it is safe to import at module load.
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

__all__ = ["browser_origin_of", "local_browser_origins", "parse_node_browser_origin"]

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
def local_browser_origins(port: int) -> tuple[str, str]:
    return _origin("http", "127.0.0.1", port), _origin("http", "localhost", port)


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
