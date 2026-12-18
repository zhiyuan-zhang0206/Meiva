# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

from pathlib import Path

from base.clock import Timers
from base.host.env.port_table import FIXED_PORTS
from base.host.system.hostport import Host
from base.host.system.probes import display_available
from base.paths import chrome_mcp_socket

from .mcp_socket_bridge import CONNECT_TIMEOUT_S
from .session import BrowserRoutes


# meiva:note
# The browser routes of a process for `home`: the local Chrome MCP socket of the fixed CDP port,
# and the SSH targets `remote_hosts.toml` registers. No route needs a credential for the host.
def browser_routes(*, home: Path, timers: Timers, host: Host) -> BrowserRoutes:
    home = home.resolve()
    socket = chrome_mcp_socket(home, FIXED_PORTS["browser"])
    local_display = display_available(host=host)
    return BrowserRoutes(
        home=home,
        local_available=lambda: local_display or socket.exists(),
        timers=timers,
        connect_timeout_s=CONNECT_TIMEOUT_S,
    )
