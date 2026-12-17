# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

import httpx
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.contracts import MACHINE_ENDPOINTS_PATH
from base.clock import Timers
from base.cluster.machine import gateway_api_base, gateway_auth_headers
from base.cluster.machine.boot import gateway_access_from_environment
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config.domains.general import GeneralSettings
from base.config.domains.sandbox import SandboxSettings
from base.config.domains.services.settings import ServiceSettings
from base.host.net.http_dial import get
from base.host.system.hostport import Host
from base.host.system.probes import display_available
from base.paths import chrome_mcp_socket

from .session import BrowserRoutes

_PEER_ENDPOINTS = TypeAdapter(dict[str, str | None])


# meiva:note
# The browser routes of a process that booted `env` (`boot_process_environment`) for `home`. The
# gateway access is rebuilt per request, so a changed `.env` launch fact reaches the next one.
def browser_routes_from_environment(
    env: Mapping[str, str],
    *,
    home: Path,
    timers: Timers,
    host: Host,
) -> BrowserRoutes:
    home = home.resolve()
    values = dict(env)
    services = ServiceSettings.from_environment(values)
    machine = ConfiguredMachineIdentity(GeneralSettings.from_environment(values))
    local_machine: str | None = None
    with suppress(RuntimeError, OSError, ValueError):
        local_machine = machine.name()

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

    socket = chrome_mcp_socket(home, services.browser_cdp_port)
    local_display = services.browser_enabled and display_available(host=host)
    return BrowserRoutes(
        home=home,
        local_machine=local_machine,
        local_available=lambda: local_display or socket.exists(),
        peers=peers,
        headers=lambda: gateway_auth_headers(gateway_access_from_environment(values, home=home)),
        timers=timers,
        connect_timeout_s=SandboxSettings.from_environment(values).mcp_connect_timeout_seconds,
    )
