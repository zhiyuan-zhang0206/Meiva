"""The shared Chrome's tools on the local MCP surface, forwarded to the browser daemon."""

import asyncio
import logging
from collections.abc import Sequence
from functools import partial
from pathlib import Path

from mcp import types

from base.api_contracts.host.caller_identity import CALLER_IDENTITY_RECOVERY
from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva_meta_harness.browser_http.external_mcp.protocol import McpTool, McpToolContext
from meiva_meta_harness.desktop.mcp_socket_bridge import (
    CONNECT_TIMEOUT_S,
    SocketLink,
    dial_unix_socket,
)

_log = logging.getLogger(__name__)

_PREFIX = "chrome_"
_DAEMON = "chrome MCP daemon"
# meiva:note
# The daemon lists under the lock that runs its browser calls, and a client gives up on a server
# that is slow to list, taking every other tool with it.
LIST_TIMEOUT_S = 5.0
_LIST_RETRY_S = 0.25
_CALLER: dict[str, object] = {
    "type": "string",
    "description": "The agent_uuid claim_identity returned to this session.",
}


def _published(raw: object) -> dict[str, object]:
    """One daemon tool under its surface name, with the `caller` that owns the page."""
    tool = types.Tool.model_validate(raw)
    published: dict[str, object] = dict(tool.input_schema)
    properties = published.get("properties", {})
    required = published.get("required", [])
    if not is_object_dict(properties) or not is_object_list(required):
        raise TypeError(f"browser tool {tool.name!r} publishes no argument schema")
    schema = {
        **published,
        "properties": {**properties, "caller": _CALLER},
        "required": [*required, "caller"],
    }
    renamed = tool.model_copy(update={"name": _PREFIX + tool.name, "input_schema": schema})
    return renamed.model_dump(mode="json", by_alias=True, exclude_none=True)


def _as_is(result: dict[str, object]) -> dict[str, object]:
    return result


class SharedChromeTools:
    """An `McpToolSource` over the daemon's socket, one connection for each request.

    The daemon keeps each Agent's page under its UUID, so a connection carries no state.
    """

    def __init__(
        self,
        socket_path: Path,
        *,
        list_timeout_s: float = LIST_TIMEOUT_S,
        call_timeout_s: float = CONNECT_TIMEOUT_S,
    ) -> None:
        self._socket_path = socket_path
        self._list_timeout_s = list_timeout_s
        self._call_timeout_s = call_timeout_s
        self._last_listed: tuple[dict[str, object], ...] = ()

    async def _ask(self, payload: dict[str, object], *, timeout_s: float) -> object:
        reader, writer = await dial_unix_socket(
            str(self._socket_path), service_label=_DAEMON, attempts=1
        )
        link = SocketLink(
            reader,
            writer,
            service_label=_DAEMON,
            timeout_reader=lambda: timeout_s,
            extra_fields={},
        )
        try:
            return await link.request(payload)
        finally:
            link.close()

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
        except (OSError, TimeoutError, RuntimeError) as exc:
            reason = failure or exc
            _log.warning("Shared Chrome tools not listed: %s: %s", type(reason).__name__, reason)
            return self._last_listed
        if not is_object_list(listed):
            raise TypeError(
                "the chrome daemon answered list_tools with something other than a list"
            )
        self._last_listed = tuple(_published(tool) for tool in listed)
        return self._last_listed

    def find(self, name: str) -> McpTool | None:
        if not name.startswith(_PREFIX):
            return None
        return McpTool(name, {}, partial(self._call, name.removeprefix(_PREFIX)), reply=_as_is)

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
        except (FileNotFoundError, ConnectionError) as exc:
            raise RuntimeError(f"The shared Chrome is not running on this machine: {exc}") from exc
        except TimeoutError as exc:
            raise RuntimeError(
                f"The shared Chrome did not answer within {self._call_timeout_s:g}s; "
                "the action may still happen"
            ) from exc
        # The daemon's result as it is, so an image stays an image.
        return types.CallToolResult.model_validate(result).model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
