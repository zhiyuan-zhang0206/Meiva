# meiva:link meiva_builtins/mcps/docs/chrome/chrome.md

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from mcp.types import CallToolResult, ListToolsResult, Tool

from base.clock import Timers
from base.host.boundary.json_values import is_object_dict
from base.host.remote_hosts import (
    RemoteHostConfig,
    TargetResolutionError,
    load_remote_hosts,
    parse_target_selector,
    resolve_target,
)

from .remote_pages import REMOTE_TOOLS, public_page_schema, require_remote_tool

type LocalRequest = Callable[[dict[str, object]], Awaitable[object]]


class SshBrowserSession(Protocol):
    config: RemoteHostConfig

    async def list_tools(self) -> list[Tool]: ...

    async def call_tool(
        self, name: str, args: Mapping[str, object], *, workspace: Path
    ) -> CallToolResult: ...

    async def close(self) -> None: ...


class SshBrowserFactory(Protocol):
    def __call__(
        self,
        config: RemoteHostConfig,
        *,
        timers: Timers,
        tasks: asyncio.TaskGroup,
        connect_timeout_s: float,
    ) -> SshBrowserSession: ...


@dataclass(frozen=True)
class BrowserRoutes:
    home: Path
    local_available: Callable[[], bool]
    timers: Timers
    connect_timeout_s: float


class RoutedBrowserSession:
    def __init__(
        self,
        routes: BrowserRoutes,
        *,
        local_request: LocalRequest,
        ssh_browser_factory: SshBrowserFactory,
    ) -> None:
        self.client_agent_id: UUID | None = None
        self.client_workspace: Callable[[], Path] | None = None
        self._routes = routes
        self._local = local_request
        self._ssh_browser_factory = ssh_browser_factory
        self._ssh: dict[tuple[str, UUID], SshBrowserSession] = {}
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
                ssh = self._ssh_browser_factory(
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
        if agent_id is None or self.client_workspace is None:
            raise ValueError("Remote Chrome requires a Meiva agent identity")
        require_remote_tool(name, arguments)
        workspace = await asyncio.to_thread(self.client_workspace)
        config = hosts[target.name]
        key = (target.name, agent_id)
        session = self._ssh.get(key)
        if session is None or session.config != config:
            if session is not None:
                await session.close()
            session = self._ssh_browser_factory(
                config,
                timers=self._routes.timers,
                tasks=self._tasks,
                connect_timeout_s=self._routes.connect_timeout_s,
            )
            self._ssh[key] = session
        return await session.call_tool(name, arguments, workspace=workspace)

    async def _call_local(
        self,
        name: str,
        args: dict[str, object],
        agent_id: UUID | None,
    ) -> CallToolResult:
        request: dict[str, object] = {"method": "call_tool", "tool": name, "args": args}
        if agent_id is not None:
            request["agent_id"] = str(agent_id)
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
