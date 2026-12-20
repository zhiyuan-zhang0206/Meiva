"""Tools exposed by external MCP servers. Call `meiva.mcps.<server>.<tool>(...)`
with the tool's named arguments."""

# meiva:note
# Package door. This `__init__` IS the agent-facing `meiva.mcps` namespace, its docstring above is what `meiva.help()` shows, so the package notes live in this comment. It is the facade: it reads the bound context and hands plain values to the `_`-private submodules behind it (see meiva/mcps/docs/structure.meiva.okf.md). `_tools` holds the proxies and the call funnel; `_clients` and `_remote` are the client of the per-machine MCP daemon socket; `_oauth` is the OAuth 2.1 client and token storage for remote (`url`) servers; `_daemon` is the shared per-machine daemon process (`python -m meiva_meta_harness.entrypoints.mcp_server`, ops roster session "mcp-daemon") with `_policy`, `_plan`, `_startup` and `_wire` as its strict decision modules and `_guards` as its socket and process effects; `_browser` and `_computer` are the daemon's in-process line clients for the browser-mcp and computer-mcp services. Every submodule is private on purpose: `meiva.mcps.<name>` resolves to an MCP server proxy, so a public submodule would shadow the server of the same name. For the same reason the server configuration (`meiva.mcps.config`, imported by meiva_meta_harness/cli/ and meiva_meta_harness/operations/ops/) stays outside this package.
# meiva:link meiva/mcps/docs/structure.md

from __future__ import annotations

import os
import sys
import time
import types
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from base.host.env.agent_env import (
    AGENT_ID_ENV,
    CHROME_MCP_SOCKET_ENV,
    COMPUTER_MCP_SOCKET_ENV,
    MEIVA_HOME_ENV,
    host_sdk_socket_from,
)
from meiva.mcps import _tools
from meiva.mcps.clients import McpClients
from meiva.mcps.config import (
    MCPCallError as MCPCallError,
)
from meiva.mcps.config import (
    MCPConnectError as MCPConnectError,
)
from meiva.mcps.config import (
    MCPError as MCPError,
)
from meiva.mcps.config import (
    MCPToolNotFound as MCPToolNotFound,
)
from meiva.mcps.config import (
    ToolInfo as ToolInfo,
)
from meiva.mcps.config import (
    load_mcp_config,
)
from meiva.sdk_surface import attachment_transport, process_context
from meiva.support.lifecycle import release_agent_chrome_pages as release_agent_chrome_pages

# The module whose `call_raw` every tool call funnels through, text form and `raw` form alike.
# The SDK metering wrapper replaces that attribute (`meiva/sdk_surface/metering.py`), so it reaches
# the module through this name instead of importing the private `_tools`.
call_funnel = _tools


# meiva:note
# What this process's tools run against, read from the bound context once: its daemon client (dialed on the first request; the SDK never starts servers), the request timeout that client holds, the disk cache and the context's agent identity. A proxy keeps the source it was created with.
def _source() -> _tools.ToolSource:
    context = process_context.current_context()
    clients = context.clients.get(McpClients)
    return _tools.ToolSource(
        remote=clients,
        timeout_seconds=clients.timeout_seconds,
        cache=_tools.DiskCache(context.require_meiva_home() / "mcp_cache"),
        identity=context.identity,
        now=context.require_clock().now().timestamp(),
    )


def load_config() -> dict[str, dict[str, object]]:
    """Merged MCP server map (machine `$MEIVA_HOME/mcp.json` + plugin-bundled `.mcp.json`).

    Returns an empty dict when nothing is configured.

    Raises:
        MCPError: a source file fails to parse / has a non-dict `mcpServers`.
    """
    return load_mcp_config(home=process_context.current_context().require_meiva_home())


_DIRECT_DESCRIPTIONS: dict[str, str] = {
    "chrome": "Shared Chrome browser MCP server (direct local socket).",
    "computer_use": "Shared desktop computer-use MCP server (direct local socket).",
}


def _direct_node_home(environ: Mapping[str, str] | None = None) -> Path | None:
    env = os.environ if environ is None else environ
    raw_home = env.get(MEIVA_HOME_ENV)
    if raw_home:
        return Path(raw_home)
    raw_host = host_sdk_socket_from(env)
    if not raw_host:
        return None
    host_sock = Path(raw_host)
    return host_sock.parent.parent if host_sock.parent.name == "run" else host_sock.parent


def _direct_desktop_socket(name: str, environ: Mapping[str, str] | None = None) -> Path | None:
    from base.paths import chrome_mcp_socket_candidates, computer_mcp_socket

    env = os.environ if environ is None else environ
    if name == "chrome":
        if explicit := env.get(CHROME_MCP_SOCKET_ENV):
            return Path(explicit)
        if host_sdk_socket_from(env) and (home := _direct_node_home(env)) is not None:
            matches = chrome_mcp_socket_candidates(home)
            if matches:
                return matches[0]
        return None
    if name == "computer_use":
        if explicit := env.get(COMPUTER_MCP_SOCKET_ENV):
            return Path(explicit)
        if host_sdk_socket_from(env) and (home := _direct_node_home(env)) is not None:
            candidate = computer_mcp_socket(home)
            if candidate.exists():
                return candidate
        return None
    return None


def _codeact_agent_id(environ: Mapping[str, str] | None = None) -> int | None:
    env = os.environ if environ is None else environ
    raw = env.get(AGENT_ID_ENV)
    if raw:
        with suppress(ValueError):
            return int(raw)
    host = attachment_transport.node_host_client()
    if host is not None:
        with suppress(OSError, ValueError, RuntimeError):
            alias = host.identity().alias
            if alias is not None:
                return int(alias)
    return None


def _direct_desktop_source(
    name: str, sock: Path, *, environ: Mapping[str, str] | None = None
) -> _tools.ToolSource:
    from meiva.mcps.browser import DirectBrowserClient
    from meiva.mcps.computer import DirectComputerClient

    env = os.environ if environ is None else environ
    timeout_s = 60.0
    if raw_timeout := env.get("MEIVA_MCP_CONNECT_TIMEOUT_SECONDS"):
        with suppress(ValueError):
            timeout_s = float(raw_timeout)
    remote: _tools.McpRemoteProtocol = (
        DirectBrowserClient(
            sock, timeout_seconds=timeout_s, agent_id_resolver=lambda: _codeact_agent_id(env)
        )
        if name == "chrome"
        else DirectComputerClient(
            sock, timeout_seconds=timeout_s, agent_id_resolver=lambda: _codeact_agent_id(env)
        )
    )
    home = _direct_node_home(env) or sock.parent
    return _tools.ToolSource(
        remote=remote,
        timeout_seconds=timeout_s,
        cache=_tools.DiskCache(home / "mcp_cache"),
        identity=None,
        now=time.time(),
    )


def direct_desktop_proxy(name: str, environ: Mapping[str, str]) -> _tools.ServerProxy | None:
    sock = _direct_desktop_socket(name, environ)
    if sock is None:
        return None
    return _tools.ServerProxy(
        name, _direct_desktop_source(name, sock, environ=environ), _DIRECT_DESCRIPTIONS.get(name)
    )


def _direct_server_names() -> list[str]:
    return [name for name in ("chrome", "computer_use") if _direct_desktop_socket(name) is not None]


def _server_names() -> list[str]:
    names = set(_direct_server_names())
    if process_context.ambient_context() is not None:
        names.update(load_config())
    return sorted(names)


# meiva:note
# The one-line `description` a server's configuration declares: None when it declares none, a `TypeError` naming the server when it declares a non-string. A bad configuration fails the render of `meiva.help(meiva.mcps)` instead of being listed bare.
def _declared_description(server: str, entry: dict[str, object]) -> str | None:
    description = entry.get("description")
    if description is None:
        return None
    if not isinstance(description, str):
        raise TypeError(f"{server}: description must be a string, got {type(description).__name__}")
    return description


def __getattr__(name: str) -> _tools.ServerProxy:
    """`meiva.mcps.<server>` lazily returns server proxy (module-level PEP 562)."""
    if name.startswith("_"):
        raise AttributeError(name)
    direct_sock = _direct_desktop_socket(name)
    if direct_sock is not None and (
        process_context.ambient_context() is None
        or bool(host_sdk_socket_from(os.environ))
        or bool(
            os.environ.get(CHROME_MCP_SOCKET_ENV if name == "chrome" else COMPUTER_MCP_SOCKET_ENV)
        )
    ):
        return _tools.ServerProxy(
            name, _direct_desktop_source(name, direct_sock), _DIRECT_DESCRIPTIONS.get(name)
        )
    config = load_config()
    if name not in config:
        raise AttributeError(
            f"meiva.mcps has no server {name!r} (not configured in `$MEIVA_HOME/mcp.json`; have: {sorted(config)})"
        )
    description = _declared_description(name, config[name])
    return _tools.ServerProxy(name, _source(), description)


def __dir__() -> list[str]:
    """List every configured server name."""
    return _server_names()


class _McpsModule(types.ModuleType):
    """The class of the `meiva.mcps` module object itself.

    Carries `__all_for_meiva__` as a property, like `meiva.skills`: the agent-visible members are
    every configured server (`meiva.mcps.<server>`, served by the module `__getattr__`), and the servers come from `$MEIVA_HOME/mcp.json` and the plugins'
    bundled `.mcp.json`, so the list is live rather than a literal. Only this list decides what
    `help()` and the metering wrappers see; a new public name or submodule here widens nothing.
    """

    @property
    def __all_for_meiva__(self) -> list[str]:
        """The configured server names, sorted. Includes direct CodeAct desktop sockets."""
        if process_context.ambient_context() is not None or _direct_server_names():
            return _server_names()
        return []


sys.modules[__name__].__class__ = _McpsModule
