"""Local MCP desktop tools, forwarded to the configured daemons on this host."""

import asyncio
import logging
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from mcp import types

from base.api_contracts.host.caller_identity import CALLER_IDENTITY_RECOVERY
from base.api_contracts.host.desktop_mcp import DesktopMcpService
from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva_meta_harness.browser_http.external_mcp import BRIDGED_DESKTOP_RULES
from meiva_meta_harness.browser_http.external_mcp.protocol import McpTool, McpToolContext
from meiva_meta_harness.desktop.mcp_socket_bridge import (
    CONNECT_TIMEOUT_S,
    NotDeliveredError,
    SocketLink,
    dial_unix_socket,
)

_log = logging.getLogger(__name__)

# meiva:note
# Chrome can be busy under its browser lock. Bound discovery independently for each daemon
# so a client does not give up on the entire local tool list.
LIST_TIMEOUT_S = 5.0
_LIST_RETRY_S = 0.25
_CALLER: dict[str, object] = {
    "type": "string",
    "description": "The agent_uuid claim_identity returned to this session.",
}


def _published(prefix: str, raw: object) -> dict[str, object]:
    """One daemon tool under its surface name, with the `caller` that owns the action."""
    tool = types.Tool.model_validate(raw)
    published: dict[str, object] = dict(tool.input_schema)
    properties = published.get("properties", {})
    required = published.get("required", [])
    if not is_object_dict(properties) or not is_object_list(required):
        raise TypeError(f"desktop tool {tool.name!r} publishes no argument schema")
    schema = {
        **published,
        "properties": {**properties, "caller": _CALLER},
        "required": [*required, "caller"],
    }
    renamed = tool.model_copy(update={"name": prefix + tool.name, "input_schema": schema})
    return renamed.model_dump(mode="json", by_alias=True, exclude_none=True)


def _as_is(result: dict[str, object]) -> dict[str, object]:
    return result


class _DaemonTools:
    """One connection per request. The daemon tracks ownership by Agent UUID."""

    def __init__(
        self,
        service: DesktopMcpService,
        socket_path: Path,
        list_timeout_s: float,
        call_timeout_s: float,
    ) -> None:
        self.instructions = BRIDGED_DESKTOP_RULES[service]
        self._daemon = f"{service} MCP daemon"
        self._prefix = f"{service}_"
        self._socket_path = socket_path
        self._list_timeout_s = list_timeout_s
        self._call_timeout_s = call_timeout_s
        self._last_listed: tuple[dict[str, object], ...] = ()

    async def _ask(self, payload: dict[str, object], *, timeout_s: float) -> object:
        try:
            reader, writer = await dial_unix_socket(
                str(self._socket_path), service_label=self._daemon, attempts=1
            )
        except OSError as exc:
            raise RuntimeError(f"The {self._daemon} is not running on this host: {exc}") from exc
        link = SocketLink(
            reader,
            writer,
            service_label=self._daemon,
            timeout_reader=lambda: timeout_s,
            extra_fields={},
        )
        try:
            return await link.request(payload)
        except NotDeliveredError as exc:
            raise RuntimeError(f"The {self._daemon} closed before delivery") from exc
        finally:
            link.close()

    def _catalog(self, listed: object) -> tuple[dict[str, object], ...]:
        if not is_object_list(listed):
            raise TypeError("list_tools did not return a list")
        return tuple(_published(self._prefix, tool) for tool in listed)

    async def descriptors(self) -> Sequence[dict[str, object]]:
        """What the daemon publishes now, else what it last published here (none before that).

        Until the daemon has published once, a failed listing is retried within the same time
        limit: a starting daemon answers before its browser session is up, and a client that
        got no tools does not ask again.
        """
        failure: Exception | None = None
        try:
            async with asyncio.timeout(self._list_timeout_s):
                while True:
                    try:
                        listed = await self._ask(
                            {"method": "list_tools"}, timeout_s=self._list_timeout_s
                        )
                        break
                    except (OSError, RuntimeError) as exc:
                        if self._last_listed:
                            raise
                        failure = exc
                    await asyncio.sleep(_LIST_RETRY_S)
            self._last_listed = self._catalog(listed)
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            reason = failure if failure and isinstance(exc, TimeoutError) else exc
            _log.warning("%s tools not listed: %s: %s", self._daemon, type(reason).__name__, reason)
        return self._last_listed

    def find(self, name: str) -> McpTool | None:
        if not name.startswith(self._prefix):
            return None
        return McpTool(name, {}, partial(self._call, name.removeprefix(self._prefix)), reply=_as_is)

    async def _call(self, tool: str, args: object, context: McpToolContext) -> dict[str, object]:
        if not is_object_dict(args):
            raise ValueError("tools/call arguments must be an object")
        caller = args.get("caller")
        if not isinstance(caller, str):
            raise TypeError(f"caller is required. {CALLER_IDENTITY_RECOVERY}")
        payload: dict[str, object] = {
            "method": "call_tool",
            "tool": tool,
            "args": {key: value for key, value in args.items() if key != "caller"},
            "agent_id": await context.require_caller(caller),
        }
        try:
            result = await self._ask(payload, timeout_s=self._call_timeout_s)
        except OSError as exc:
            # A lost reply does not mean the daemon missed the action. Never replay it.
            raise RuntimeError(
                f"No reply from the {self._daemon} ({type(exc).__name__}). "
                "The action may still happen. Check its outcome before repeating it."
            ) from exc
        # The daemon's result as it is, so an image stays an image.
        if not is_object_dict(result):
            raise TypeError(f"The {self._daemon} did not return a tool result")
        _ = types.CallToolResult.model_validate(result)
        return result


class DesktopTools:
    """The local tool catalog and instructions follow the same configured sockets."""

    def __init__(
        self,
        *,
        chrome_socket: Path | None = None,
        computer_socket: Path | None = None,
        list_timeout_s: float = LIST_TIMEOUT_S,
        call_timeout_s: float = CONNECT_TIMEOUT_S,
    ) -> None:
        sockets: dict[DesktopMcpService, Path | None] = {
            "chrome": chrome_socket,
            "computer": computer_socket,
        }
        self._sources = tuple(
            _DaemonTools(service, path, list_timeout_s, call_timeout_s)
            for service, path in sockets.items()
            if path is not None
        )
        self.instructions = "\n".join(source.instructions for source in self._sources)

    async def descriptors(self) -> Sequence[dict[str, object]]:
        catalogs = await asyncio.gather(*(source.descriptors() for source in self._sources))
        return tuple(tool for catalog in catalogs for tool in catalog)

    def find(self, name: str) -> McpTool | None:
        for source in self._sources:
            if (tool := source.find(name)) is not None:
                return tool
        return None
