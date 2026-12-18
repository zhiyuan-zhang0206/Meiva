# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

import httpx
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.contracts import MACHINE_ENDPOINTS_PATH
from base.clock import Timers
from base.cluster.machine import gateway_api_base, gateway_auth_headers
from base.cluster.machine.boot import gateway_access_from_environment
from base.host.env.port_table import FIXED_PORTS
from base.host.net.http_dial import get
from base.host.system.hostport import Host
from base.host.system.probes import display_available
from base.paths import chrome_mcp_socket

from .mcp_socket_bridge import CONNECT_TIMEOUT_S
from .session import BrowserRoutes

_PEER_ENDPOINTS = TypeAdapter(dict[str, str | None])


# meiva:note
# The browser routes of a process for `home`, named `machine_name` by its launcher (None or a
# blank name: no local machine). `env` is the launch environment the gateway access is read
# from; it is rebuilt per request, so a changed launch fact reaches the next one. The local Chrome
# MCP socket is the fixed CDP port's.
def browser_routes(
    env: Mapping[str, str],
    *,
    home: Path,
    machine_name: str | None,
    timers: Timers,
    host: Host,
) -> BrowserRoutes:
    home = home.resolve()
    values = dict(env)
    local_machine = (machine_name or "").strip() or None

    def peers() -> dict[str, str | None]:
        access = gateway_access_from_environment(values, home=home)
        url = gateway_api_base(access.gateway_url)
        try:
            response = get(f"{url}{MACHINE_ENDPOINTS_PATH}", headers=gateway_auth_headers(access))
            response = response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(
                f"Chrome peer directory returned HTTP {exc.response.status_code}"
            ) from None
        except httpx.RequestError as exc:
            raise RuntimeError(
                f"Chrome peer directory request failed ({type(exc).__name__})"
            ) from None
        try:
            return _PEER_ENDPOINTS.validate_json(response.content)
        except ValidationError:
            raise ValueError("Chrome peer directory returned an invalid response") from None

    socket = chrome_mcp_socket(home, FIXED_PORTS["browser"])
    local_display = display_available(host=host)
    return BrowserRoutes(
        home=home,
        local_machine=local_machine,
        local_available=lambda: local_display or socket.exists(),
        peers=peers,
        headers=lambda: gateway_auth_headers(gateway_access_from_environment(values, home=home)),
        timers=timers,
        connect_timeout_s=CONNECT_TIMEOUT_S,
    )
