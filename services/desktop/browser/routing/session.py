# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path

from mcp.types import CallToolResult, ListToolsResult, Tool

from base.agents.context.browser_identity import hosted_browser_identity
from base.clock import Timers
from base.host.boundary.json_values import is_object_dict
from base.host.remote_hosts import (
    TargetResolutionError,
    load_remote_hosts,
    parse_target_selector,
    resolve_target,
)
from base.paths import workspace_path

from .remote_pages import REMOTE_TOOLS, public_page_schema, require_remote_tool
from .ssh_browser import SshBrowser

type LocalRequest = Callable[[dict[str, object]], Awaitable[object]]


@dataclass(frozen=True)
class BrowserRoutes:
    home: Path
    local_available: Callable[[], bool]
    timers: Timers
    connect_timeout_s: float
    verify_caller: Callable[[str, str, str], dict[str, object]] | None = None


class RoutedBrowserSession:
    def __init__(
        self,
        routes: BrowserRoutes,
        *,
        local_request: LocalRequest,
    ) -> None:
        self.client_agent_id: int | None = None
        self.browser_caller: str | None = None
        self._routes = routes
        self._local = local_request
        self._ssh: dict[tuple[str, int], SshBrowser] = {}
        self._lock = asyncio.Lock()
        self._lifetime = AsyncExitStack()
        self._tasks = asyncio.TaskGroup()

    async def start(self) -> None:
        await self._lifetime.enter_async_context(self._tasks)

    async def close(self) -> None:
        async with AsyncExitStack() as stack:
            stack.push_async_callback(self._lifetime.aclose)
            for session in self._ssh.values():
                stack.push_async_callback(session.close)
            self._ssh.clear()

    async def _local_request(self, request: dict[str, object]) -> object:
        if not self._routes.local_available():
            raise RuntimeError(
                "Local Chrome is unavailable. Run `meiva computer list` and pass "
                "host='ssh://<alias>'."
            )
        return await self._local(request)

    def _catalog(self, raw: object) -> ListToolsResult:
        result = ListToolsResult.model_validate({"tools": raw})
        return ListToolsResult(tools=[_with_host(tool) for tool in result.tools])

    async def list_tools(self) -> ListToolsResult:
        async with self._lock:
            return await self._list_tools()

    async def _list_tools(self) -> ListToolsResult:
        if self._routes.local_available():
            with suppress(ConnectionError, RuntimeError, ValueError):
                return self._catalog(await self._local_request({"method": "list_tools"}))
        for cfg in load_remote_hosts(home=self._routes.home).values():
            async with AsyncExitStack() as stack:
                ssh = SshBrowser(
                    cfg,
                    timers=self._routes.timers,
                    tasks=self._tasks,
                    connect_timeout_s=self._routes.connect_timeout_s,
                )
                stack.push_async_callback(ssh.close)
                try:
                    tools = await ssh.list_tools()
                except (RuntimeError, OSError, ValueError):
                    continue
                return ListToolsResult(
                    tools=[_with_host(tool) for tool in tools if tool.name in REMOTE_TOOLS]
                )
        raise RuntimeError(
            "Chrome tools are unavailable. Run `meiva computer list` to discover targets."
        )

    async def call_tool(self, name: str, args: Mapping[str, object]) -> CallToolResult:
        async with self._lock:
            return await self._call_tool(name, args)

    async def _call_tool(self, name: str, args: Mapping[str, object]) -> CallToolResult:
        arguments = dict(args)
        host = arguments.pop("host", None)
        caller = self.browser_caller
        agent_id = self.client_agent_id
        kind, _ = parse_target_selector(host)
        if kind == "local":
            return await self._call_local(name, arguments, agent_id)
        if kind == "meiva":
            raise TargetResolutionError(
                f"Unknown cluster Chrome host {host!r}: remote Chrome resolves only from "
                "remote_hosts.toml. Register the machine there and use 'ssh://<alias>'."
            )
        hosts = load_remote_hosts(home=self._routes.home)
        target = resolve_target(host, ssh_aliases=hosts, cluster_machines=())
        if target.kind == "local":
            return await self._call_local(name, arguments, agent_id)
        if agent_id is None or agent_id <= 0:
            raise ValueError("Remote Chrome requires a Meiva agent identity")
        require_remote_tool(name, arguments)
        await self._identify(caller, agent_id)
        workspace = workspace_path(self._routes.home, agent_id)
        config = hosts[target.name]
        key = (target.name, agent_id)
        session = self._ssh.get(key)
        if session is None or session.config != config:
            if session is not None:
                await session.close()
            session = SshBrowser(
                config,
                timers=self._routes.timers,
                tasks=self._tasks,
                connect_timeout_s=self._routes.connect_timeout_s,
            )
            self._ssh[key] = session
        return await session.call_tool(name, arguments, workspace=workspace)

    async def _identify(self, caller: object, agent_id: int) -> None:
        if not isinstance(caller, str) or not caller:
            raise ValueError("Remote Chrome requires an agent-host caller credential")
        verifier = self._routes.verify_caller
        if verifier is None:
            claims = await asyncio.to_thread(
                hosted_browser_identity, self._routes.home, "identify", caller, ""
            )
        else:
            claims = verifier("identify", caller, "")
        if claims.get("agent_id") != agent_id:
            raise ValueError("Chrome caller credential does not belong to this agent")

    async def _call_local(
        self,
        name: str,
        args: dict[str, object],
        agent_id: int | None,
    ) -> CallToolResult:
        request: dict[str, object] = {"method": "call_tool", "tool": name, "args": args}
        if agent_id is not None:
            request["agent_id"] = agent_id
        return CallToolResult.model_validate(await self._local_request(request))


def _with_host(tool: Tool) -> Tool:
    tool = public_page_schema(tool)
    if tool.name not in REMOTE_TOOLS:
        return tool
    schema = dict(tool.input_schema)
    properties = schema.get("properties")
    schema["properties"] = {
        **(properties if is_object_dict(properties) else {}),
        "host": {
            "type": "string",
            "description": "Chrome target. Omit for local, or use ssh://<alias>.",
        },
    }
    return tool.model_copy(update={"input_schema": schema})
