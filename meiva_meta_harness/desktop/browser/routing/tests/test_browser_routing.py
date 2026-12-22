import asyncio
from collections.abc import Mapping
from pathlib import Path

import pytest
from mcp.types import CallToolResult, Tool

from base.clock import Timers
from base.clock.tests.fakes import system_clock
from base.host.remote_hosts import RemoteHostConfig, TargetResolutionError
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.desktop.browser.routing.session import BrowserRoutes, RoutedBrowserSession
from meiva_meta_harness.desktop.browser.routing.ssh_browser import SshBrowser


def _routes(home: Path, *, local_available: bool) -> BrowserRoutes:
    return BrowserRoutes(
        home=home,
        local_available=lambda: local_available,
        timers=system_clock(),
        connect_timeout_s=2,
    )


async def test_local_listing_offers_the_host_argument(tmp_path: Path) -> None:
    async def local(request: dict[str, object]) -> object:
        assert request == {"method": "list_tools"}
        return [{"name": "take_snapshot", "inputSchema": {"type": "object"}}]

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=True),
        local_request=local,
        ssh_browser_factory=SshBrowser,
    )
    tools = await session.list_tools()
    host = tools.tools[0].input_schema["properties"]["host"]
    assert "ssh://<alias>" in host["description"]
    assert "meiva://" not in host["description"]


async def test_without_local_chrome_or_ssh_targets_the_tools_are_unavailable(
    tmp_path: Path,
) -> None:
    async def local(_: dict[str, object]) -> object:
        pytest.fail("headless Chrome must not dial a local socket")

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=False),
        local_request=local,
        ssh_browser_factory=SshBrowser,
    )
    with pytest.raises(RuntimeError, match="Chrome tools are unavailable"):
        _ = await session.list_tools()
    with pytest.raises(RuntimeError, match="Local Chrome is unavailable"):
        await session.call_tool("take_snapshot", {})


async def test_a_cluster_selector_is_refused_with_the_ssh_route(tmp_path: Path) -> None:
    async def impossible(_: dict[str, object]) -> object:
        pytest.fail("a cluster selector must not reach a local browser")

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=True),
        local_request=impossible,
        ssh_browser_factory=SshBrowser,
    )
    session.client_agent_id = agent_uuid(427)
    with pytest.raises(TargetResolutionError, match="ssh://<alias>"):
        await session.call_tool("take_snapshot", {"host": "meiva://main-mini"})


@pytest.mark.parametrize(
    "host", ["10.0.0.2", "ssh://missing", "meiva://../host", "http://other", "local\n"]
)
async def test_invalid_host_fails_before_network_access(tmp_path: Path, host: str) -> None:
    async def impossible(_: dict[str, object]) -> object:
        pytest.fail("invalid host must not reach a local browser")

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=False),
        local_request=impossible,
        ssh_browser_factory=SshBrowser,
    )
    session.client_agent_id = agent_uuid(12)
    with pytest.raises(ValueError):
        await session.call_tool("take_snapshot", {"host": host})


class _RecordingSshBrowser:
    def __init__(
        self,
        config: RemoteHostConfig,
        calls: list[tuple[str, str, dict[str, object], Path]],
    ) -> None:
        self.config = config
        self.calls = calls

    async def list_tools(self) -> list[Tool]:
        return []

    async def call_tool(
        self, name: str, args: Mapping[str, object], *, workspace: Path
    ) -> CallToolResult:
        self.calls.append((self.config.alias, name, dict(args), workspace))
        return CallToolResult(content=[])

    async def close(self) -> None:
        return None


async def test_an_ssh_call_needs_agent_identity_and_uses_agent_scoped_session_and_workspace(
    tmp_path: Path,
) -> None:
    _ = (tmp_path / "remote_hosts.toml").write_text('[hosts.box]\nos = "linux"\n', encoding="utf-8")
    created: list[_RecordingSshBrowser] = []
    calls: list[tuple[str, str, dict[str, object], Path]] = []

    def factory(
        config: RemoteHostConfig,
        *,
        timers: Timers,
        tasks: asyncio.TaskGroup,
        connect_timeout_s: float,
    ) -> _RecordingSshBrowser:
        _ = (timers, tasks, connect_timeout_s)
        browser = _RecordingSshBrowser(config, calls)
        created.append(browser)
        return browser

    async def local(_: dict[str, object]) -> object:
        pytest.fail("an ssh:// call must not reach the local browser")

    session = RoutedBrowserSession(
        _routes(tmp_path, local_available=True),
        local_request=local,
        ssh_browser_factory=factory,
    )
    session.client_workspace = lambda: tmp_path / str(session.client_agent_id)
    await session.start()
    try:
        with pytest.raises(ValueError, match="requires a Meiva agent identity"):
            await session.call_tool("take_snapshot", {"host": "ssh://box"})
        assert created == []
        assert calls == []

        session.client_agent_id = agent_uuid(7)
        _ = await session.call_tool("take_snapshot", {"host": "ssh://box"})
        _ = await session.call_tool("take_snapshot", {"host": "ssh://box"})
        assert len(created) == 1
        assert calls == [
            ("box", "take_snapshot", {}, tmp_path / str(agent_uuid(7))),
            ("box", "take_snapshot", {}, tmp_path / str(agent_uuid(7))),
        ]

        session.client_agent_id = agent_uuid(8)
        _ = await session.call_tool("take_snapshot", {"host": "ssh://box"})
        assert len(created) == 2
        assert created[0] is not created[1]
        assert calls[-1] == ("box", "take_snapshot", {}, tmp_path / str(agent_uuid(8)))
        assert tmp_path / str(agent_uuid(7)) != tmp_path / str(agent_uuid(8))
    finally:
        await session.close()
